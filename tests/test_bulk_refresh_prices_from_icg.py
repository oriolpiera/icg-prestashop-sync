from decimal import Decimal
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from apps.catalog.models import Combination, Price, Product


def _fake_price_row(icg_id, size, color, vat, amount):
    return (icg_id, size, color, vat, amount)


@pytest.mark.django_db
class TestBulkRefreshPricesFromICGCommand:
    def test_float_equal_price_is_not_marked_as_changed(self):
        product = Product.objects.create(icg_id=1001, reference="0300393", name="Product")
        combination = Combination.objects.create(
            product=product,
            icg_size="***",
            icg_color="Y367",
        )
        price = Price.objects.create(
            combination=combination,
            amount_ex_vat=Decimal("3.29"),
            vat_rate=Decimal("21.00"),
            sync_required=False,
        )

        rows = [_fake_price_row(1001, "***", "Y367", 21.0, 3.29)]

        with patch(
            "apps.icg.management.commands.bulk_refresh_prices_from_icg.ICGCatalogReader"
        ) as reader_cls:
            reader_cls.return_value.fetch_all_price_rows.return_value = rows
            out = StringIO()
            call_command("bulk_refresh_prices_from_icg", stdout=out)

        price.refresh_from_db()
        assert price.amount_ex_vat == Decimal("3.29")
        assert price.vat_rate == Decimal("21.00")
        assert price.sync_required is False
        assert "0 updated" in out.getvalue()

    def test_float_precision_artifacts_are_normalized(self):
        product = Product.objects.create(icg_id=1001, reference="0300393", name="Product")
        combination = Combination.objects.create(
            product=product,
            icg_size="***",
            icg_color="Y367",
        )
        price = Price.objects.create(
            combination=combination,
            amount_ex_vat=Decimal("1.64"),
            vat_rate=Decimal("21.00"),
            sync_required=False,
        )
        rows = [_fake_price_row(1001, "***", "Y367", 21.0, 1.6400000000000001)]

        with patch(
            "apps.icg.management.commands.bulk_refresh_prices_from_icg.ICGCatalogReader"
        ) as reader_cls:
            reader_cls.return_value.fetch_all_price_rows.return_value = rows
            out = StringIO()
            call_command("bulk_refresh_prices_from_icg", stdout=out)

        price.refresh_from_db()
        assert price.amount_ex_vat == Decimal("1.64")
        assert price.sync_required is False
        assert "0 updated" in out.getvalue()

    def test_updates_changed_price_and_can_filter_by_product_reference(self):
        target_product = Product.objects.create(
            icg_id=9199,
            reference="0300393",
            name="Product Target",
        )
        target_combination = Combination.objects.create(
            product=target_product,
            icg_size="***",
            icg_color="Y367",
        )
        target_price = Price.objects.create(
            combination=target_combination,
            amount_ex_vat=Decimal("2.14"),
            vat_rate=Decimal("21.00"),
            sync_required=False,
        )

        other_product = Product.objects.create(
            icg_id=1002,
            reference="OTHER",
            name="Other Product",
        )
        other_combination = Combination.objects.create(
            product=other_product,
            icg_size="***",
            icg_color="RED",
        )
        other_price = Price.objects.create(
            combination=other_combination,
            amount_ex_vat=Decimal("2.00"),
            vat_rate=Decimal("21.00"),
            sync_required=False,
        )

        rows = [
            _fake_price_row(9199, "***", "Y367", 21.0, 3.29),
            _fake_price_row(1002, "***", "RED", 21.0, 3.00),
        ]

        with patch(
            "apps.icg.management.commands.bulk_refresh_prices_from_icg.ICGCatalogReader"
        ) as reader_cls:
            reader_cls.return_value.fetch_all_price_rows.return_value = rows
            out = StringIO()
            call_command(
                "bulk_refresh_prices_from_icg",
                "--product-reference",
                "0300393",
                stdout=out,
            )

        target_price.refresh_from_db()
        other_price.refresh_from_db()

        assert target_price.amount_ex_vat == Decimal("3.29")
        assert target_price.vat_rate == Decimal("21.00")
        assert target_price.sync_required is True
        assert other_price.amount_ex_vat == Decimal("2.00")
        assert other_price.sync_required is False
        assert "1 updated" in out.getvalue()

    def test_blank_product_reference_is_rejected(self):
        product = Product.objects.create(icg_id=1001, reference="0300393", name="Product")
        combination = Combination.objects.create(
            product=product,
            icg_size="***",
            icg_color="Y367",
        )
        price = Price.objects.create(
            combination=combination,
            amount_ex_vat=Decimal("2.14"),
            vat_rate=Decimal("21.00"),
            sync_required=False,
        )

        with (
            patch(
                "apps.icg.management.commands.bulk_refresh_prices_from_icg.ICGCatalogReader"
            ) as reader_cls,
            pytest.raises(CommandError, match="Product reference cannot be blank"),
        ):
            call_command(
                "bulk_refresh_prices_from_icg",
                "--product-reference",
                "  ",
                stdout=StringIO(),
            )

        reader_cls.assert_not_called()
        price.refresh_from_db()
        assert price.amount_ex_vat == Decimal("2.14")
        assert price.sync_required is False

    def test_include_all_updates_inactive_combination_of_hidden_product(self):
        product = Product.objects.create(
            icg_id=1001,
            reference="HIDDEN",
            name="Hidden Product",
            visible_web=False,
        )
        combination = Combination.objects.create(
            product=product,
            icg_size="***",
            icg_color="Y367",
            active=False,
        )
        price = Price.objects.create(
            combination=combination,
            amount_ex_vat=Decimal("2.14"),
            vat_rate=Decimal("21.00"),
            sync_required=False,
        )
        rows = [_fake_price_row(1001, "***", "Y367", 21.0, 3.29)]

        with patch(
            "apps.icg.management.commands.bulk_refresh_prices_from_icg.ICGCatalogReader"
        ) as reader_cls:
            reader_cls.return_value.fetch_all_price_rows.return_value = rows
            call_command("bulk_refresh_prices_from_icg", stdout=StringIO())
            price.refresh_from_db()
            assert price.amount_ex_vat == Decimal("2.14")
            assert price.sync_required is False

            out = StringIO()
            call_command("bulk_refresh_prices_from_icg", "--include-all", stdout=out)

        price.refresh_from_db()
        assert price.amount_ex_vat == Decimal("3.29")
        assert price.sync_required is True
        assert "1 updated" in out.getvalue()
