import logging
from datetime import datetime
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from apps.catalog.models import Combination, Manufacturer, Price, Product, Stock
from apps.icg.services import ICGCatalogReader
from apps.sync.cursor_service import advance_cursor, get_or_create_cursor
from apps.sync.models import SyncCursorSource, SyncJob, SyncJobType

logger = logging.getLogger(__name__)


def _make_aware(dt: datetime) -> datetime:
    if timezone.is_naive(dt):
        return timezone.make_aware(dt)
    return dt


def _escape(value: str) -> str:
    return value.replace("{", "").replace("}", "").replace("'", "").strip()


def _normalize_ean13(value) -> str:
    if not value:
        return ""
    raw = str(value).strip()
    if not raw:
        return ""
    parts = [part for part in raw.split() if part]
    if len(parts) > 1:
        logger.warning("Normalizing multi-value EAN13 %r to first token %r", raw, parts[0])
    normalized = parts[0] if parts else raw
    return normalized[:32]


def _refresh_rows(rows: list, persist_row_fn) -> dict:
    if not rows:
        return {"status": "skipped", "reason": "not_found", "processed": 0, "skipped": 0}

    processed = 0
    skipped = 0
    for row in rows:
        result, _, _ = persist_row_fn(row)
        if result is None:
            skipped += 1
        else:
            processed += 1

    status = "updated" if processed else "skipped"
    return {"status": status, "processed": processed, "skipped": skipped}


def _persist_product_row(row) -> tuple[str | None, datetime, str | None]:
    icg_id = int(row[0])
    reference = str(row[1]).strip()
    modified_at = _make_aware(row[11])

    if not icg_id or not reference:
        logger.warning(
            "Skipping product row with missing icg_id=%s or reference=%s", icg_id, reference
        )
        return None, modified_at, None

    icg_size = _escape(str(row[2]))
    icg_color = _escape(str(row[3]))
    ean13 = _normalize_ean13(row[4])
    name = str(row[6]).strip() if row[6] else ""
    visible_web = str(row[12]).strip().upper() == "T"
    manufacturer_code = str(row[13]).strip() if row[13] else ""
    manufacturer_name = str(row[14]).strip() if row[14] else ""
    discontinued = str(row[15]).strip().upper() == "T"

    with transaction.atomic():
        manufacturer = None
        if manufacturer_code:
            manufacturer_name = manufacturer_name or manufacturer_code
            manufacturer, manufacturer_created = Manufacturer.objects.get_or_create(
                icg_code=manufacturer_code,
                defaults={
                    "name": manufacturer_name,
                    "last_icg_modified_date": modified_at,
                },
            )
            manufacturer_changed = False
            manufacturer_update_fields: list[str] = []
            if not manufacturer_created and manufacturer.name != manufacturer_name:
                manufacturer.name = manufacturer_name
                manufacturer.sync_required = True
                manufacturer_changed = True
                manufacturer_update_fields.extend(["name", "sync_required"])
            if not manufacturer_created and manufacturer.last_icg_modified_date != modified_at:
                manufacturer.last_icg_modified_date = modified_at
                manufacturer_changed = True
                manufacturer_update_fields.append("last_icg_modified_date")
            if manufacturer_changed:
                manufacturer.save(update_fields=[*manufacturer_update_fields, "updated_at"])

        product, created = Product.objects.get_or_create(
            icg_id=icg_id,
            defaults={
                "reference": reference,
                "name": name,
                "manufacturer": manufacturer,
                "visible_web": visible_web,
                "discontinued": False,
                "last_icg_modified_date": modified_at,
                "sync_required": True,
            },
        )
        if not created:
            # Serialize concurrent imports/refreshes for the same product so
            # the discontinued flag is recomputed from the latest combinations.
            product = Product.objects.select_for_update().get(pk=product.pk)
        prod_changed = created
        product_update_fields: list[str] = []
        if not created:
            if product.reference != reference:
                product.reference = reference
                prod_changed = True
                product_update_fields.append("reference")
            if product.name != name:
                product.name = name
                prod_changed = True
                product_update_fields.append("name")
            if product.manufacturer != manufacturer:
                product.manufacturer = manufacturer
                prod_changed = True
                product_update_fields.append("manufacturer")
            if product.visible_web != visible_web:
                product.visible_web = visible_web
                prod_changed = True
                product_update_fields.append("visible_web")
            if product.last_icg_modified_date != modified_at:
                product.last_icg_modified_date = modified_at
                product_update_fields.append("last_icg_modified_date")

        combination, comb_created = Combination.objects.get_or_create(
            product=product,
            icg_size=icg_size,
            icg_color=icg_color,
            defaults={
                "ean13": ean13,
                "active": not discontinued,
                "last_icg_modified_date": modified_at,
                "sync_required": True,
            },
        )
        comb_changed = comb_created
        combination_update_fields: list[str] = []
        if not comb_created:
            if combination.ean13 != ean13:
                combination.ean13 = ean13
                comb_changed = True
                combination_update_fields.append("ean13")
            if combination.active == discontinued:
                combination.active = not discontinued
                comb_changed = True
                combination_update_fields.append("active")
            if combination.last_icg_modified_date != modified_at:
                combination.last_icg_modified_date = modified_at
                combination_update_fields.append("last_icg_modified_date")
            if comb_changed:
                combination.sync_required = True
                combination_update_fields.append("sync_required")
            if combination_update_fields:
                combination.save(update_fields=[*combination_update_fields, "updated_at"])

        # ICG marks DESCATALOGADO per combination row. The product is only
        # discontinued when none of its combinations remain active.
        product_discontinued = not Combination.objects.filter(product=product, active=True).exists()
        if product.discontinued != product_discontinued:
            product.discontinued = product_discontinued
            prod_changed = True
            product_update_fields.append("discontinued")
        if prod_changed:
            product.sync_required = True
            product_update_fields.append("sync_required")
        if product_update_fields:
            product.save(update_fields=[*product_update_fields, "updated_at"])

        if prod_changed or comb_changed:
            SyncJob.objects.create(
                job_type=SyncJobType.IMPORT_PRODUCTS,
                entity_type="combination",
                entity_key=f"{icg_id}/{icg_size}/{icg_color}",
                payload={
                    "icg_id": icg_id,
                    "reference": reference,
                    "product_id": product.pk,
                    "combination_id": combination.pk,
                },
            )

    return f"{icg_id}/{icg_size}/{icg_color}", modified_at, str(icg_id)


def _persist_price_row(row) -> tuple[str | None, datetime, str | None]:
    modified_at = _make_aware(row[12])
    icg_id = int(row[1])
    icg_size = _escape(str(row[2]))
    icg_color = _escape(str(row[3]))
    vat_rate = row[8]
    amount_ex_vat = row[9]
    discount_percent = row[5]

    if not icg_id:
        logger.warning("Skipping price row with missing icg_id")
        return None, modified_at, None

    with transaction.atomic():
        product = Product.objects.filter(icg_id=icg_id).first()
        if not product:
            logger.warning("Product icg_id=%s not found for price import, skipping", icg_id)
            return None, modified_at, None

        combination = Combination.objects.filter(
            product=product, icg_size=icg_size, icg_color=icg_color
        ).first()
        if not combination:
            logger.warning(
                "Combination not found for product %s size=%s color=%s, skipping",
                icg_id,
                icg_size,
                icg_color,
            )
            return None, modified_at, None

        price, created = Price.objects.get_or_create(
            combination=combination,
            defaults={
                "amount_ex_vat": amount_ex_vat,
                "vat_rate": vat_rate,
                "last_icg_modified_date": modified_at,
                "sync_required": True,
            },
        )
        changed = created
        price_update_fields: list[str] = []
        if not created:
            if price.amount_ex_vat != amount_ex_vat:
                price.amount_ex_vat = amount_ex_vat
                changed = True
                price_update_fields.append("amount_ex_vat")
            if price.vat_rate != vat_rate:
                price.vat_rate = vat_rate
                changed = True
                price_update_fields.append("vat_rate")
            if price.last_icg_modified_date != modified_at:
                price.last_icg_modified_date = modified_at
                price_update_fields.append("last_icg_modified_date")
            if changed:
                price.sync_required = True
                price_update_fields.append("sync_required")
            if price_update_fields:
                price.save(update_fields=[*price_update_fields, "updated_at"])

        discount_changed = False
        current_discount = Decimal(str(product.discount_percent))
        new_discount = Decimal(str(discount_percent or 0))
        if current_discount != new_discount:
            product.discount_percent = new_discount
            product.discount_sync_required = True
            product.save(update_fields=["discount_percent", "discount_sync_required", "updated_at"])
            discount_changed = True

        if changed or discount_changed:
            SyncJob.objects.create(
                job_type=SyncJobType.IMPORT_PRICES,
                entity_type="price",
                entity_key=f"{icg_id}/{icg_size}/{icg_color}",
                payload={
                    "icg_id": icg_id,
                    "combination_id": combination.pk,
                    "amount_ex_vat": str(amount_ex_vat),
                    "discount_percent": str(discount_percent),
                },
            )

    return f"{icg_id}/{icg_size}/{icg_color}", modified_at, str(icg_id)


def _persist_stock_row(row) -> tuple[str | None, datetime, str | None]:
    modified_at = _make_aware(row[8])
    icg_id = int(row[0])
    icg_size = _escape(str(row[1]))
    icg_color = _escape(str(row[2]))
    warehouse_code = str(row[3]).strip() if row[3] else ""
    raw_quantity = int(row[7]) if row[7] else 0
    quantity = raw_quantity if raw_quantity > 0 else 0

    if not icg_id:
        logger.warning("Skipping stock row with missing icg_id")
        return None, modified_at, None

    if warehouse_code != "01":
        logger.debug("Skipping stock for warehouse %s (icg_id=%s)", warehouse_code, icg_id)
        return None, modified_at, None

    with transaction.atomic():
        product = Product.objects.filter(icg_id=icg_id).first()
        if not product:
            logger.warning("Product icg_id=%s not found for stock import, skipping", icg_id)
            return None, modified_at, None

        combination = Combination.objects.filter(
            product=product, icg_size=icg_size, icg_color=icg_color
        ).first()
        if not combination:
            logger.warning(
                "Combination not found for product %s size=%s color=%s, skipping",
                icg_id,
                icg_size,
                icg_color,
            )
            return None, modified_at, None

        stock, created = Stock.objects.get_or_create(
            combination=combination,
            defaults={
                "warehouse_code": warehouse_code,
                "quantity": quantity,
                "last_icg_modified_date": modified_at,
                "sync_required": True,
            },
        )
        changed = created
        stock_update_fields: list[str] = []
        if not created:
            if stock.quantity != quantity:
                stock.quantity = quantity
                changed = True
                stock_update_fields.append("quantity")
            if stock.warehouse_code != warehouse_code:
                stock.warehouse_code = warehouse_code
                changed = True
                stock_update_fields.append("warehouse_code")
            if stock.last_icg_modified_date != modified_at:
                stock.last_icg_modified_date = modified_at
                stock_update_fields.append("last_icg_modified_date")
            if changed:
                stock.sync_required = True
                stock_update_fields.append("sync_required")
            if stock_update_fields:
                stock.save(update_fields=[*stock_update_fields, "updated_at"])

        if changed:
            SyncJob.objects.create(
                job_type=SyncJobType.IMPORT_STOCK,
                entity_type="stock",
                entity_key=f"{icg_id}/{icg_size}/{icg_color}",
                payload={
                    "icg_id": icg_id,
                    "combination_id": combination.pk,
                    "quantity": quantity,
                },
            )

    return f"{icg_id}/{icg_size}/{icg_color}", modified_at, str(icg_id)


def _import_source(
    source: SyncCursorSource,
    fetch_fn,
    persist_row_fn,
    max_rows: int = 5000,
) -> dict:
    cursor = get_or_create_cursor(source)
    cursor_at = cursor.last_modified_at
    last_source_key = cursor.last_source_key or ""

    processed = 0
    skipped = 0
    all_hard = True

    while True:
        try:
            rows, has_more = fetch_fn(cursor_at, last_source_key, limit=max_rows)
        except Exception:
            logger.exception(
                "Failed to fetch %s rows from ICG at cursor %s", source.value, cursor_at
            )
            break

        if not rows:
            logger.info("No new %s to import from ICG", source.value)
            break

        last_row_date: datetime | None = cursor_at

        for row in rows:
            try:
                result, row_date, source_key = persist_row_fn(row)
                last_row_date = row_date
                if source_key is not None:
                    last_source_key = source_key
                if result is not None:
                    processed += 1
                else:
                    skipped += 1
            except Exception:
                logger.exception(
                    "Hard failure persisting %s row, cursor will not advance past this point: %s",
                    source.value,
                    row[0] if row else "?",
                )
                all_hard = False
                break

        if all_hard and last_row_date is not None:
            if last_row_date != cursor_at:
                advance_cursor(source, last_row_date, last_source_key)
                cursor_at = last_row_date
            elif last_source_key:
                advance_cursor(source, cursor_at, last_source_key)
            else:
                logger.info(
                    "Cursor stalled at %s (no timestamp or source key progress), breaking",
                    cursor_at,
                )
                break

        if not has_more or not all_hard:
            break

    logger.info(
        "ICG %s import: processed=%d skipped=%d cursor=%s",
        source.value,
        processed,
        skipped,
        cursor_at,
    )

    return {
        "status": "success",
        "source": source.value,
        "processed": processed,
        "skipped": skipped,
    }


def import_products() -> dict:
    logger.info("Starting ICG product import")
    reader = ICGCatalogReader()

    def fetch_fn(cursor_at, last_source_key="", limit=5000):
        return reader.fetch_products_after(cursor_at, last_source_key=last_source_key, limit=limit)

    return _import_source(SyncCursorSource.PRODUCTS, fetch_fn, _persist_product_row)


def import_prices() -> dict:
    logger.info("Starting ICG price import")
    reader = ICGCatalogReader()

    def fetch_fn(cursor_at, last_source_key="", limit=5000):
        return reader.fetch_prices_after(cursor_at, last_source_key=last_source_key, limit=limit)

    return _import_source(SyncCursorSource.PRICES, fetch_fn, _persist_price_row)


def import_stock() -> dict:
    logger.info("Starting ICG stock import")
    reader = ICGCatalogReader()

    def fetch_fn(cursor_at, last_source_key="", limit=5000):
        return reader.fetch_stock_after(cursor_at, last_source_key=last_source_key, limit=limit)

    return _import_source(SyncCursorSource.STOCK, fetch_fn, _persist_stock_row)


def refresh_product_from_icg(product_id: int) -> dict:
    product = Product.objects.get(pk=product_id)
    rows = ICGCatalogReader().fetch_product_rows(product.icg_id)
    return _refresh_rows(rows, _persist_product_row)


def refresh_combination_from_icg(combination_id: int) -> dict:
    combination = Combination.objects.select_related("product").get(pk=combination_id)
    rows = ICGCatalogReader().fetch_combination_rows(
        combination.product.icg_id,
        combination.icg_size,
        combination.icg_color,
    )
    return _refresh_rows(rows, _persist_product_row)


def refresh_price_from_icg(price_id: int) -> dict:
    price = Price.objects.select_related("combination__product").get(pk=price_id)
    rows = ICGCatalogReader().fetch_price_rows(
        price.combination.product.icg_id,
        price.combination.icg_size,
        price.combination.icg_color,
    )
    return _refresh_rows(rows, _persist_price_row)


def refresh_stock_from_icg(stock_id: int) -> dict:
    stock = Stock.objects.select_related("combination__product").get(pk=stock_id)
    rows = ICGCatalogReader().fetch_stock_rows(
        stock.combination.product.icg_id,
        stock.combination.icg_size,
        stock.combination.icg_color,
    )
    return _refresh_rows(rows, _persist_stock_row)
