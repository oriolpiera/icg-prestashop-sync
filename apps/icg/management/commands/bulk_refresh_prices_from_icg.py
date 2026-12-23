import logging
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError

from apps.catalog.models import Combination
from apps.icg.services import ICGCatalogReader

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Bulk refresh prices from ICG for visible_web products with active combinations"

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Show what would be updated without making changes",
        )
        parser.add_argument(
            "--product-reference",
            action="append",
            dest="product_references",
            default=[],
            help=(
                "Only refresh prices for this product reference "
                "(repeatable, e.g. --product-reference 0300393)"
            ),
        )
        parser.add_argument(
            "--include-all",
            action="store_true",
            help=(
                "Include inactive combinations and hidden/discontinued products. "
                "Default scope is visible_web products with active combinations."
            ),
        )

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        raw_references = options["product_references"]
        if any(not reference.strip() for reference in raw_references):
            raise CommandError(
                "Product reference cannot be blank. "
                "Omit --product-reference to refresh all products."
            )
        product_references = [reference.strip() for reference in raw_references]

        self.stdout.write("Building combination lookup...")

        if options["include_all"]:
            combos = Combination.objects.all()
        else:
            combos = Combination.objects.filter(
                product__visible_web=True,
                active=True,
                product__discontinued=False,
            )
        combos = combos.select_related("product", "price")
        if product_references:
            combos = combos.filter(product__reference__in=product_references)

        combo_map = {}
        tracked_icg_ids = set()
        for combo in combos:
            key = (combo.product.icg_id, combo.icg_size, combo.icg_color)
            combo_map[key] = combo
            tracked_icg_ids.add(combo.product.icg_id)

        self.stdout.write(
            f"Tracking {len(combo_map)} combinations across {len(tracked_icg_ids)} ICG products"
        )

        self.stdout.write("Fetching ALL prices from ICG (this may take a minute)...")
        reader = ICGCatalogReader()

        try:
            rows = reader.fetch_all_price_rows()
        except Exception as e:
            logger.error(f"Error fetching prices from ICG: {e}")
            self.stderr.write(self.style.ERROR(f"Failed to fetch prices: {e}"))
            return

        self.stdout.write(f"Fetched {len(rows)} price rows from ICG")

        updated = 0
        skipped = 0
        total = 0

        for row in rows:
            total += 1
            icg_id = int(row[0])

            if icg_id not in tracked_icg_ids:
                continue

            size = str(row[1]).strip()
            color = str(row[2]).strip()
            key = (icg_id, size, color)

            combo = combo_map.get(key)
            if not combo:
                skipped += 1
                continue

            price_obj = getattr(combo, "price", None)
            if not price_obj:
                skipped += 1
                continue

            new_vat = Decimal(str(row[3])).quantize(Decimal("0.01"))
            new_amount = Decimal(str(row[4])).quantize(Decimal("0.01"))

            if dry_run:
                old_amount = price_obj.amount_ex_vat
                if old_amount != new_amount or price_obj.vat_rate != new_vat:
                    self.stdout.write(
                        f"  Would update {icg_id}/{size}/{color}: amount "
                        f"{old_amount} -> {new_amount}, vat {price_obj.vat_rate} -> {new_vat}"
                    )
                    updated += 1
            else:
                changed = False
                if price_obj.amount_ex_vat != new_amount:
                    price_obj.amount_ex_vat = new_amount
                    changed = True
                if price_obj.vat_rate != new_vat:
                    price_obj.vat_rate = new_vat
                    changed = True
                if changed:
                    price_obj.sync_required = True
                    price_obj.save(
                        update_fields=["amount_ex_vat", "vat_rate", "sync_required", "updated_at"]
                    )
                    updated += 1

            if total % 10000 == 0:
                self.stdout.write(
                    f"  Progress: {total} rows processed, {updated} updated, {skipped} skipped"
                )

        self.stdout.write(
            self.style.SUCCESS(
                f"Done: {updated} updated, {skipped} skipped (of {total} total ICG rows)"
            )
        )
