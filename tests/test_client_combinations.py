from unittest.mock import Mock

from apps.prestashop.client import PrestashopClient


def _response(payload: str, status_code: int = 200):
    response = Mock()
    response.status_code = status_code
    response.text = payload
    response.headers = {}
    return response


def _combination_xml(
    comb_id: int,
    product_ps_id: int,
    ean13: str = "",
    default_on: str = "",
) -> str:
    return (
        "<prestashop>"
        "<combination>"
        f"<id>{comb_id}</id>"
        f"<id_product>{product_ps_id}</id_product>"
        f"<ean13>{ean13}</ean13>"
        "<price>0</price>"
        f"<default_on>{default_on}</default_on>"
        "<associations><product_option_values/></associations>"
        "</combination>"
        "</prestashop>"
    )


def _combination_list_xml(entries: list[dict]) -> str:
    nodes = []
    for entry in entries:
        pov_nodes = "".join(
            f"<product_option_value><id>{value_id}</id></product_option_value>"
            for value_id in entry["attribute_value_ids"]
        )
        nodes.append(
            "<combination>"
            f"<id>{entry['id']}</id>"
            f"<id_product>{entry['id_product']}</id_product>"
            f"<ean13>{entry.get('ean13', '')}</ean13>"
            f"<associations><product_option_values>{pov_nodes}"
            "</product_option_values></associations>"
            "</combination>"
        )
    return f"<prestashop><combinations>{''.join(nodes)}</combinations></prestashop>"


BLANK_XML = (
    "<prestashop><combination>"
    "<id></id><id_product></id_product><ean13></ean13><price></price>"
    "<minimal_quantity></minimal_quantity><default_on></default_on>"
    "<associations><product_option_values/></associations>"
    "</combination></prestashop>"
)


def _client(handlers: list[tuple[str, str, str]]) -> PrestashopClient:
    """handlers: list of (method, url_substring, response_xml), matched in order."""

    def request(method, url, **kwargs):  # noqa: ANN001, ANN003
        full_url = url
        if kwargs.get("params"):
            query = "&".join(f"{key}={value}" for key, value in kwargs["params"].items())
            full_url = f"{url}?{query}"
        for i, (h_method, h_match, h_payload) in enumerate(handlers):
            if h_method == method and h_match in full_url:
                handlers.pop(i)
                return _response(h_payload)
        raise AssertionError(f"unexpected request: {method} {full_url}")

    session = Mock()
    session.request.side_effect = request
    return PrestashopClient(session=session)


class TestUpsertCombinationStaleMapping:
    def _settings(self, settings):
        settings.PRESTASHOP_BASE_URL = "https://shop.example.com"
        settings.PRESTASHOP_API_KEY = "secret"
        settings.PRESTASHOP_DEFAULT_LANGUAGE_ID = 1

    def test_put_payload_blanks_default_on(self, settings):
        self._settings(settings)
        handlers = [
            ("GET", "/api/combinations/5", _combination_xml(5, 1792, default_on="1")),
            ("PUT", "/api/combinations/5", ""),
        ]
        client = _client(handlers)

        result = client.upsert_combination(1792, "4005401675785", [10], prestashop_id=5)

        assert result == 5
        put_call = None
        for call in client.session.request.call_args_list:
            if call.args[0] == "PUT":
                put_call = call
        assert put_call is not None
        payload = put_call.kwargs["data"]
        from xml.etree import ElementTree

        comb_node = ElementTree.fromstring(payload).find("./combination")
        assert (comb_node.findtext("default_on") or "") == ""

    def test_stale_mapping_relinks_by_ean_instead_of_cross_product_put(self, settings):
        self._settings(settings)
        handlers = [
            # mapped combination actually belongs to product 9797
            ("GET", "/api/combinations/38462", _combination_xml(38462, 9797, default_on="1")),
            # the target product has a combination with the same ean13
            (
                "GET",
                "/api/combinations?",
                _combination_list_xml(
                    [
                        {
                            "id": 77,
                            "id_product": 1792,
                            "attribute_value_ids": [10],
                            "ean13": "OTHER",
                        },
                        {
                            "id": 88,
                            "id_product": 1792,
                            "attribute_value_ids": [11],
                            "ean13": "4005401675785",
                        },
                    ]
                ),
            ),
            ("GET", "/api/combinations/88", _combination_xml(88, 1792)),
            ("PUT", "/api/combinations/88", ""),
        ]
        client = _client(handlers)

        result = client.upsert_combination(1792, "4005401675785", [11], prestashop_id=38462)

        assert result == 88
        methods_urls = [
            (call.args[0], call.args[1]) for call in client.session.request.call_args_list
        ]
        assert not any(method == "PUT" and "38462" in url for method, url in methods_urls)

    def test_stale_mapping_creates_new_combination_when_unrelinkable(self, settings):
        self._settings(settings)
        handlers = [
            ("GET", "/api/combinations/38462", _combination_xml(38462, 9797, default_on="1")),
            (
                "GET",
                "/api/combinations?",
                _combination_list_xml(
                    [{"id": 77, "id_product": 1792, "attribute_value_ids": [99]}]
                ),
            ),
            ("GET", "/api/combinations?schema=blank", BLANK_XML),
            ("POST", "/api/combinations", _combination_xml(164332, 1792)),
        ]
        client = _client(handlers)

        result = client.upsert_combination(1792, "4005401675785", [10], prestashop_id=38462)

        assert result == 164332
        methods = [call.args[0] for call in client.session.request.call_args_list]
        assert "PUT" not in methods
        assert "POST" in methods

    def test_stale_mapping_relinks_by_attribute_set_when_no_ean(self, settings):
        self._settings(settings)
        handlers = [
            ("GET", "/api/combinations/23619", _combination_xml(23619, 8085, default_on="1")),
            (
                "GET",
                "/api/combinations?",
                _combination_list_xml(
                    [{"id": 66, "id_product": 1503, "attribute_value_ids": [40, 50]}]
                ),
            ),
            ("GET", "/api/combinations/66", _combination_xml(66, 1503)),
            ("PUT", "/api/combinations/66", ""),
        ]
        client = _client(handlers)

        result = client.upsert_combination(1503, "", [40, 50], prestashop_id=23619)

        assert result == 66

    def test_two_repairs_with_same_client_do_not_overwrite_first_one(self, settings):
        self._settings(settings)
        handlers = [
            # Repair A: stale 111 -> relink to combination 88 by ean13, then PUT.
            ("GET", "/api/combinations/111", _combination_xml(111, 9797, default_on="1")),
            (
                "GET",
                "/api/combinations?display=full",
                _combination_list_xml(
                    [
                        {
                            "id": 88,
                            "id_product": 1792,
                            "attribute_value_ids": [11],
                            "ean13": "EAN-A",
                        }
                    ]
                ),
            ),
            ("GET", "/api/combinations/88", _combination_xml(88, 1792, ean13="EAN-A")),
            ("PUT", "/api/combinations/88", ""),
            # Repair B: stale 222 would match 88 by attributes through a stale
            # cache; since the PUT dropped it, the list is refetched (empty for
            # B's attributes) and a fresh combination is created instead.
            ("GET", "/api/combinations/222", _combination_xml(222, 9798, default_on="1")),
            ("GET", "/api/combinations?display=full", _combination_list_xml([])),
            ("GET", "/api/combinations?schema=blank", BLANK_XML),
            ("POST", "/api/combinations", _combination_xml(164999, 1792, ean13="EAN-B")),
        ]
        client = _client(handlers)

        result_a = client.upsert_combination(1792, "EAN-A", [11], prestashop_id=111)
        result_b = client.upsert_combination(1792, "EAN-B", [11], prestashop_id=222)

        assert result_a == 88
        assert result_b == 164999
        puts = [
            call.args[1] for call in client.session.request.call_args_list if call.args[0] == "PUT"
        ]
        assert len(puts) == 1
        assert puts[0].endswith("/api/combinations/88")
