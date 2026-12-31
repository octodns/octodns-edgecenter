#
#
#

from os.path import dirname, join
from unittest import TestCase
from unittest.mock import Mock, call

from helpers import UNMANAGED, with_managed_by, without_managed_by
from requests_mock import ANY
from requests_mock import mock as requests_mock

from octodns.provider.yaml import YamlProvider
from octodns.record import Create, Delete, Record, Update
from octodns.zone import Zone

from octodns_edgecenter import (
    EdgeCenterClientBadRequest,
    EdgeCenterClientException,
    EdgeCenterClientNotFound,
    EdgeCenterProvider,
    _BaseProvider,
)


class TestEdgeCenterProvider(TestCase):
    expected = Zone("unit.tests.", [])
    source = YamlProvider(
        "test", join(dirname(__file__), "config"), escaped_semicolons=False
    )
    source.populate(expected)

    default_filters = [
        {"type": "geodns"},
        {"type": "default", "limit": 1, "strict": False},
        {"type": "first_n", "limit": 1},
    ]

    def test_populate(self):
        provider = EdgeCenterProvider("test_id", token="token")

        # TC: 400 - Bad Request.
        with requests_mock() as mock:
            mock.get(ANY, status_code=400, text='{"error":"bad body"}')

            with self.assertRaises(EdgeCenterClientBadRequest) as ctx:
                zone = Zone("unit.tests.", [])
                provider.populate(zone)
            self.assertIn('"error":"bad body"', str(ctx.exception))

        # TC: 404 - Not Found.
        with requests_mock() as mock:
            mock.get(ANY, status_code=404, text='{"error":"zone is not found"}')

            with self.assertRaises(EdgeCenterClientNotFound) as ctx:
                zone = Zone("unit.tests.", [])
                provider._client.zone(zone.name)
            self.assertIn('"error":"zone is not found"', str(ctx.exception))

        # TC: General error
        with requests_mock() as mock:
            mock.get(ANY, status_code=500, text="Things caught fire")

            with self.assertRaises(EdgeCenterClientException) as ctx:
                zone = Zone("unit.tests.", [])
                provider.populate(zone)
            self.assertEqual("Things caught fire", str(ctx.exception))

        # TC: No credentials or token error
        with requests_mock() as mock:
            with self.assertRaises(ValueError) as ctx:
                EdgeCenterProvider("test_id")
            self.assertEqual(
                "either token or login & password must be set",
                str(ctx.exception),
            )

        # TC: Auth with login password
        with requests_mock() as mock:

            def match_body(request):
                return {"username": "foo", "password": "bar"} == request.json()

            auth_url = "http://api/auth/jwt/login"
            mock.post(
                auth_url,
                additional_matcher=match_body,
                status_code=200,
                json={"access": "access"},
            )

            providerPassword = EdgeCenterProvider(
                "test_id",
                url="http://dns",
                auth_url="http://api",
                login="foo",
                password="bar",
            )
            assert mock.called

            # make sure token passed in header
            zone_rrset_url = "http://dns/zones/unit.tests/rrsets?all=true"
            mock.get(
                zone_rrset_url,
                request_headers={"Authorization": "Bearer access"},
                status_code=404,
            )
            zone = Zone("unit.tests.", [])
            assert not providerPassword.populate(zone)

        # TC: No diffs == no changes
        with requests_mock() as mock:
            base = "https://api.edgecenter.ru/dns/v2/zones/unit.tests/rrsets"
            with open("tests/fixtures/edgecenter-no-changes.json") as fh:
                mock.get(base, text=fh.read())

            zone = Zone("unit.tests.", [])
            provider.populate(zone)
            self.assertEqual(15, len(zone.records))
            self.assertEqual(
                {
                    "",
                    "_imap._tcp",
                    "_pop3._tcp",
                    "_srv._tcp",
                    "aaaa",
                    "caa",
                    "cname",
                    "excluded",
                    "mx",
                    "ptr",
                    "sub",
                    "txt",
                    "www",
                    "www.sub",
                },
                {r.name for r in zone.records},
            )
            changes = self.expected.changes(zone, provider)
            self.assertEqual(0, len(changes))

        # TC: 3 create (dynamic) + 1 removed + 7 modified
        with requests_mock() as mock:
            base = "https://api.edgecenter.ru/dns/v2/zones/unit.tests/rrsets"
            with open("tests/fixtures/edgecenter-records.json") as fh:
                mock.get(base, text=fh.read())

            zone = Zone("unit.tests.", [])
            provider.populate(zone, lenient=True)
            self.assertEqual(17, len(zone.records))
            changes = self.expected.changes(zone, provider)
            self.assertEqual(11, len(changes))
            self.assertEqual(
                3, len([c for c in changes if isinstance(c, Create)])
            )
            self.assertEqual(
                1, len([c for c in changes if isinstance(c, Delete)])
            )
            self.assertEqual(
                7, len([c for c in changes if isinstance(c, Update)])
            )

        # TC: no pools can be built
        with requests_mock() as mock:
            base = "https://api.edgecenter.ru/dns/v2/zones/unit.tests/rrsets"
            mock.get(
                base,
                json={
                    "rrsets": [
                        {
                            "name": "unit.tests.",
                            "type": "A",
                            "ttl": 300,
                            "filters": self.default_filters,
                            "resource_records": [{"content": ["7.7.7.7"]}],
                        }
                    ]
                },
            )

            zone = Zone("unit.tests.", [])
            provider.populate(zone)
            self.assertEqual(1, len(zone.records))
            record = next(iter(zone.records))
            self.assertEqual("A", record._type)
            self.assertFalse(record.dynamic)
            self.assertEqual(["7.7.7.7"], record.values)

    def test_apply(self):
        provider = EdgeCenterProvider(
            "test_id", url="http://api", token="token", strict_supports=False
        )

        # TC: Zone does not exists but can be created.
        with requests_mock() as mock:
            mock.get(ANY, status_code=404, text='{"error":"zone is not found"}')
            mock.post(ANY, status_code=200, text='{"id":1234}')

            plan = provider.plan(self.expected)
            provider.apply(plan)

        # TC: Zone does not exists and can't be created.
        with requests_mock() as mock:
            mock.get(ANY, status_code=404, text='{"error":"zone is not found"}')
            mock.post(
                ANY,
                status_code=400,
                text='{"error":"parent zone is already'
                ' occupied by another client"}',
            )

            with self.assertRaises(
                (EdgeCenterClientNotFound, EdgeCenterClientBadRequest)
            ) as ctx:
                plan = provider.plan(self.expected)
                provider.apply(plan)
            self.assertIn(
                "parent zone is already occupied by another client",
                str(ctx.exception),
            )

        resp = Mock()
        resp.json = Mock()
        provider._client._request = Mock(return_value=resp)

        with open("tests/fixtures/edgecenter-zone.json") as fh:
            zone = fh.read()

        # non-existent domain
        resp.json.side_effect = [
            EdgeCenterClientNotFound(resp),  # no zone in populate
            EdgeCenterClientNotFound(resp),  # no domain during apply
            zone,
        ]
        plan = provider.plan(self.expected)

        # TC: create all
        self.assertEqual(15, len(plan.changes))
        self.assertEqual(15, provider.apply(plan))
        self.assertFalse(plan.exists)

        provider._client._request.assert_has_calls(
            [
                call(
                    "GET",
                    "http://api/zones/unit.tests/rrsets",
                    params={"all": "true"},
                ),
                call("GET", "http://api/zones/unit.tests"),
                call("POST", "http://api/zones", data={"name": "unit.tests"}),
                call(
                    "POST",
                    "http://api/zones/unit.tests/unit.tests./A",
                    data={
                        "ttl": 300,
                        "resource_records": [
                            {"content": ["1.2.3.4"]},
                            {"content": ["1.2.3.5"]},
                        ],
                    },
                ),
                call(
                    'POST',
                    'http://api/zones/unit.tests/unit.tests./NS',
                    data={
                        'ttl': 300,
                        'resource_records': [
                            {'content': ['ns1.edgedns.ru.']},
                            {'content': ['ns2.edgedns.ru.']},
                        ],
                    },
                ),
                call(
                    "POST",
                    "http://api/zones/unit.tests/_imap._tcp.unit.tests./SRV",
                    data={
                        "ttl": 600,
                        "resource_records": [{"content": [0, 0, 0, "."]}],
                    },
                ),
                call(
                    "POST",
                    "http://api/zones/unit.tests/_pop3._tcp.unit.tests./SRV",
                    data={
                        "ttl": 600,
                        "resource_records": [{"content": [0, 0, 0, "."]}],
                    },
                ),
                call(
                    "POST",
                    "http://api/zones/unit.tests/_srv._tcp.unit.tests./SRV",
                    data={
                        "ttl": 600,
                        "resource_records": [
                            {"content": [10, 20, 30, "foo-1.unit.tests."]},
                            {"content": [12, 20, 30, "foo-2.unit.tests."]},
                        ],
                    },
                ),
                call(
                    "POST",
                    "http://api/zones/unit.tests/aaaa.unit.tests./AAAA",
                    data={
                        "ttl": 600,
                        "resource_records": [
                            {
                                "content": [
                                    "2601:644:500:e210:62f8:1dff:feb8:947a"
                                ]
                            }
                        ],
                    },
                ),
                call(
                    'POST',
                    'http://api/zones/unit.tests/caa.unit.tests./CAA',
                    data={
                        'ttl': 3600,
                        'resource_records': [
                            {'content': [0, 'issue', 'ca.unit.tests']}
                        ],
                    },
                ),
                call(
                    "POST",
                    "http://api/zones/unit.tests/cname.unit.tests./CNAME",
                    data={
                        "ttl": 300,
                        "resource_records": [{"content": ["unit.tests."]}],
                    },
                ),
                call(
                    "POST",
                    "http://api/zones/unit.tests/excluded.unit.tests./CNAME",
                    data={
                        "ttl": 3600,
                        "resource_records": [{"content": ["unit.tests."]}],
                    },
                ),
                call(
                    "POST",
                    "http://api/zones/unit.tests/mx.unit.tests./MX",
                    data={
                        "ttl": 300,
                        "resource_records": [
                            {"content": [10, "smtp-4.unit.tests."]},
                            {"content": [20, "smtp-2.unit.tests."]},
                            {"content": [30, "smtp-3.unit.tests."]},
                            {"content": [40, "smtp-1.unit.tests."]},
                        ],
                    },
                ),
                call(
                    "POST",
                    "http://api/zones/unit.tests/ptr.unit.tests./PTR",
                    data={
                        "ttl": 300,
                        "resource_records": [{"content": ["foo.bar.com."]}],
                    },
                ),
                call(
                    "POST",
                    "http://api/zones/unit.tests/sub.unit.tests./NS",
                    data={
                        "ttl": 3600,
                        "resource_records": [
                            {"content": ["6.2.3.4."]},
                            {"content": ["7.2.3.4."]},
                        ],
                    },
                ),
                call(
                    "POST",
                    "http://api/zones/unit.tests/txt.unit.tests./TXT",
                    data={
                        "ttl": 600,
                        "resource_records": [
                            {"content": ["Bah bah black sheep"]},
                            {"content": ["have you any wool."]},
                            {
                                "content": [
                                    "v=DKIM1;k=rsa;s=email;h=sha256;p=A/kinda+"
                                    "of/long/string+with+numb3rs"
                                ]
                            },
                        ],
                    },
                ),
                call(
                    "POST",
                    "http://api/zones/unit.tests/www.unit.tests./A",
                    data={
                        "ttl": 300,
                        "resource_records": [{"content": ["2.2.3.6"]}],
                    },
                ),
                call(
                    "POST",
                    "http://api/zones/unit.tests/www.sub.unit.tests./A",
                    data={
                        "ttl": 300,
                        "resource_records": [{"content": ["2.2.3.6"]}],
                    },
                ),
            ]
        )
        # expected number of total calls
        self.assertEqual(18, provider._client._request.call_count)

        # TC: delete 1 and update 1
        provider._client._request.reset_mock()
        provider._client.zone_records = Mock(
            return_value=[
                {
                    "name": "www",
                    "ttl": 300,
                    "type": "A",
                    "resource_records": [{"content": ["1.2.3.4"]}],
                },
                {
                    "name": "ttl",
                    "ttl": 600,
                    "type": "A",
                    "resource_records": [{"content": ["3.2.3.4"]}],
                },
            ]
        )

        # Domain exists, we don't care about return
        resp.json.side_effect = ["{}"]

        wanted = Zone("unit.tests.", [])
        wanted.add_record(
            Record.new(
                wanted, "ttl", {"ttl": 300, "type": "A", "value": "3.2.3.4"}
            )
        )

        plan = provider.plan(wanted)
        self.assertTrue(plan.exists)
        self.assertEqual(2, len(plan.changes))
        self.assertEqual(2, provider.apply(plan))

        provider._client._request.assert_has_calls(
            [
                call("DELETE", "http://api/zones/unit.tests/www.unit.tests./A"),
                call(
                    "PUT",
                    "http://api/zones/unit.tests/ttl.unit.tests./A",
                    data={
                        "ttl": 300,
                        "resource_records": [{"content": ["3.2.3.4"]}],
                    },
                ),
            ],
            any_order=True,
        )

        # TC: create dynamics
        provider._client._request.reset_mock()
        provider._client.zone_records = Mock(return_value=[])

        # Domain exists, we don't care about return
        resp.json.side_effect = ["{}"]

        wanted = Zone("unit.tests.", [])
        wanted.add_record(
            Record.new(
                wanted,
                "geo-simple",
                {
                    "ttl": 300,
                    "type": "A",
                    "value": "3.3.3.3",
                    "dynamic": {
                        "pools": {
                            "pool-1": {
                                "fallback": "other",
                                "values": [
                                    {"value": "1.1.1.1"},
                                    {"value": "1.1.1.2"},
                                ],
                            },
                            "pool-2": {
                                "fallback": "other",
                                "values": [{"value": "2.2.2.1"}],
                            },
                            "other": {"values": [{"value": "3.3.3.3"}]},
                        },
                        "rules": [
                            {"pool": "pool-1", "geos": ["EU-RU"]},
                            {"pool": "pool-2", "geos": ["EU"]},
                            {"pool": "other"},
                        ],
                    },
                },
            )
        )
        wanted.add_record(
            Record.new(
                wanted,
                "geo-defaults",
                {
                    "ttl": 300,
                    "type": "A",
                    "value": "3.2.3.4",
                    "dynamic": {
                        "pools": {"pool-1": {"values": [{"value": "2.2.2.1"}]}},
                        "rules": [{"pool": "pool-1", "geos": ["EU"]}],
                    },
                },
                lenient=True,
            )
        )
        wanted.add_record(
            Record.new(
                wanted,
                "cname-smpl",
                {
                    "ttl": 300,
                    "type": "CNAME",
                    "value": "en.unit.tests.",
                    "dynamic": {
                        "pools": {
                            "pool-1": {
                                "fallback": "other",
                                "values": [
                                    {"value": "ru-1.unit.tests."},
                                    {"value": "ru-2.unit.tests."},
                                ],
                            },
                            "pool-2": {
                                "fallback": "other",
                                "values": [{"value": "eu.unit.tests."}],
                            },
                            "other": {"values": [{"value": "en.unit.tests."}]},
                        },
                        "rules": [
                            {"pool": "pool-1", "geos": ["EU-RU"]},
                            {"pool": "pool-2", "geos": ["EU"]},
                            {"pool": "other"},
                        ],
                    },
                },
            )
        )
        wanted.add_record(
            Record.new(
                wanted,
                "cname-dflt",
                {
                    "ttl": 300,
                    "type": "CNAME",
                    "value": "en.unit.tests.",
                    "dynamic": {
                        "pools": {
                            "pool-1": {"values": [{"value": "eu.unit.tests."}]}
                        },
                        "rules": [{"pool": "pool-1", "geos": ["EU"]}],
                    },
                },
                lenient=True,
            )
        )
        wanted.add_record(
            Record.new(
                wanted,
                "cname-dflt-from-pool",
                {
                    "ttl": 300,
                    "type": "CNAME",
                    "value": "eu-2.unit.tests.",
                    "dynamic": {
                        "pools": {
                            "pool-1": {
                                "values": [
                                    {"value": "eu-1.unit.tests."},
                                    {"value": "eu-2.unit.tests."},
                                ]
                            }
                        },
                        "rules": [{"pool": "pool-1", "geos": ["EU"]}],
                    },
                },
                lenient=True,
            )
        )

        plan = provider.plan(wanted)
        self.assertTrue(plan.exists)
        self.assertEqual(5, len(plan.changes))
        self.assertEqual(5, provider.apply(plan))

        provider._client._request.assert_has_calls(
            [
                call(
                    "POST",
                    "http://api/zones/unit.tests/cname-dflt.unit.tests./CNAME",
                    data={
                        "ttl": 300,
                        "filters": self.default_filters,
                        "resource_records": [
                            {"content": ["en.unit.tests."]},
                            {
                                "content": ["eu.unit.tests."],
                                "meta": {"continents": ["EU"]},
                            },
                        ],
                    },
                ),
                call(
                    "POST",
                    "http://api/zones/unit.tests/cname-dflt-from-pool.unit.tests./CNAME",
                    data={
                        "ttl": 300,
                        "filters": self.default_filters,
                        "resource_records": [
                            {
                                "content": ["eu-1.unit.tests."],
                                "meta": {"continents": ["EU"]},
                            },
                            {
                                "content": ["eu-2.unit.tests."],
                                "meta": {"continents": ["EU"]},
                            },
                        ],
                    },
                ),
                call(
                    "POST",
                    "http://api/zones/unit.tests/cname-smpl.unit.tests./CNAME",
                    data={
                        "ttl": 300,
                        "filters": self.default_filters,
                        "resource_records": [
                            {
                                "content": ["en.unit.tests."],
                                "meta": {"default": True},
                            },
                            {
                                "content": ["eu.unit.tests."],
                                "meta": {"continents": ["EU"]},
                            },
                            {
                                "content": ["ru-1.unit.tests."],
                                "meta": {"countries": ["RU"]},
                            },
                            {
                                "content": ["ru-2.unit.tests."],
                                "meta": {"countries": ["RU"]},
                            },
                        ],
                    },
                ),
                call(
                    "POST",
                    "http://api/zones/unit.tests/geo-defaults.unit.tests./A",
                    data={
                        "ttl": 300,
                        "filters": self.default_filters,
                        "resource_records": [
                            {
                                "content": ["2.2.2.1"],
                                "meta": {"continents": ["EU"]},
                            },
                            {"content": ["3.2.3.4"]},
                        ],
                    },
                ),
                call(
                    "POST",
                    "http://api/zones/unit.tests/geo-simple.unit.tests./A",
                    data={
                        "ttl": 300,
                        "filters": self.default_filters,
                        "resource_records": [
                            {
                                "content": ["1.1.1.1"],
                                "meta": {"countries": ["RU"]},
                            },
                            {
                                "content": ["1.1.1.2"],
                                "meta": {"countries": ["RU"]},
                            },
                            {
                                "content": ["2.2.2.1"],
                                "meta": {"continents": ["EU"]},
                            },
                            {"content": ["3.3.3.3"], "meta": {"default": True}},
                        ],
                    },
                ),
            ]
        )

    def test_provider_hierarchy(self):
        provider = EdgeCenterProvider("test_id", token="token")
        self.assertIsInstance(provider, _BaseProvider)

    def test_dynamic_passthrough_rr_meta_roundtrip(self):
        provider = EdgeCenterProvider(
            "test_id", token="token", strict_supports=False
        )
        zone = Zone("unit.tests.", [])
        record_data = provider._data_for_A(
            "A",
            {
                "name": "unit.tests.",
                "type": "A",
                "ttl": 300,
                "filters": self.default_filters,
                "resource_records": [
                    {
                        "content": ["1.1.1.1"],
                        "meta": {
                            "countries": ["RU"],
                            "asn": [12345],
                            "ip": ["10.10.10.0/24"],
                            "latlong": [27.988056, 86.925278],
                            "notes": "passthrough",
                            "regions": ["ru-pri"],
                        },
                    },
                    {"content": ["2.2.2.2"], "meta": {"default": True}},
                ],
            },
        )
        record = Record.new(zone, "", record_data, source=provider)
        params = provider._params_for_A(record)

        first_rr = next(
            rr
            for rr in params["resource_records"]
            if rr["content"] == ["1.1.1.1"]
        )
        self.assertEqual(["RU"], first_rr["meta"]["countries"])
        self.assertEqual([12345], first_rr["meta"]["asn"])
        self.assertEqual(["10.10.10.0/24"], first_rr["meta"]["ip"])
        self.assertEqual([27.988056, 86.925278], first_rr["meta"]["latlong"])
        self.assertEqual("passthrough", first_rr["meta"]["notes"])
        self.assertEqual(["ru-pri"], first_rr["meta"]["regions"])

    def test_cname_passthrough_rr_meta_roundtrip(self):
        provider = EdgeCenterProvider(
            "test_id", token="token", strict_supports=False
        )
        zone = Zone("unit.tests.", [])
        record_data = provider._data_for_CNAME(
            "CNAME",
            {
                "name": "www.unit.tests.",
                "type": "CNAME",
                "ttl": 300,
                "filters": self.default_filters,
                "resource_records": [
                    {
                        "content": ["target.example.com"],
                        "meta": {
                            "countries": ["RU"],
                            "regions": ["ru-msk"],
                            "notes": "cname passthrough",
                        },
                    },
                    {
                        "content": ["fallback.example.com"],
                        "meta": {"default": True},
                    },
                ],
            },
        )
        record = Record.new(zone, "www", record_data, source=provider)
        passthrough = record.octodns["edgecenter"]["resource_record_meta"][0]
        self.assertEqual("target.example.com.", passthrough["value"])
        self.assertEqual(["ru-msk"], passthrough["meta"]["regions"])

        params = provider._params_for_CNAME(record)
        target_rr = next(
            rr
            for rr in params["resource_records"]
            if rr["content"] == ["target.example.com."]
        )
        self.assertEqual(["RU"], target_rr["meta"]["countries"])
        self.assertEqual(["ru-msk"], target_rr["meta"]["regions"])
        self.assertEqual("cname passthrough", target_rr["meta"]["notes"])

    def test_extract_passthrough_skips_empty_content(self):
        provider = EdgeCenterProvider("test_id", token="token")
        result = provider._extract_passthrough_rr_meta(
            {
                "resource_records": [
                    {"content": [], "meta": {"asn": [1]}},
                    {"content": ["1.1.1.1"], "meta": {"asn": [2]}},
                ]
            }
        )
        self.assertEqual(
            [{"value": "1.1.1.1", "meta": {"asn": [2]}}],
            result["edgecenter"]["resource_record_meta"],
        )

    def test_build_passthrough_meta_by_value_skips_invalid_entries(self):
        provider = EdgeCenterProvider("test_id", token="token")
        zone = Zone("unit.tests.", [])
        record = Record.new(
            zone,
            "",
            {"ttl": 300, "type": "A", "value": "1.1.1.1"},
            source=provider,
        )
        record.octodns = {
            "edgecenter": {
                "resource_record_meta": [
                    {"value": None, "meta": {"asn": [1]}},
                    {"value": "1.1.1.1", "meta": {}},
                    {"value": "2.2.2.2", "meta": {"regions": ["ru-lug"]}},
                ]
            }
        }
        result = provider._build_passthrough_meta_by_value(record)
        self.assertEqual([{"regions": ["ru-lug"]}], result["2.2.2.2"])

    def test_build_pools_skips_empty_content(self):
        provider = EdgeCenterProvider("test_id", token="token")
        pools, geo_sets, defaults = provider._build_pools(
            {
                "resource_records": [
                    {"content": [], "meta": {"default": True}},
                    {"content": ["1.1.1.1"], "meta": {"default": True}},
                ]
            },
            lambda x: x,
        )
        self.assertEqual(["1.1.1.1"], defaults)
        self.assertEqual(
            [{"value": "1.1.1.1"}], pools[provider.DEFAULT_POOL]["values"]
        )

    def test_params_for_geo_rule_without_meta(self):
        provider = EdgeCenterProvider(
            "test_id", token="token", strict_supports=False
        )
        zone = Zone("unit.tests.", [])
        record = Record.new(
            zone,
            "",
            {
                "ttl": 300,
                "type": "A",
                "values": ["1.1.1.1"],
                "dynamic": {
                    "pools": {"pool-0": {"values": [{"value": "1.1.1.1"}]}},
                    "rules": [{"pool": "pool-0"}],
                },
            },
            source=provider,
        )
        params = provider._params_for_A(record)
        self.assertEqual([{"content": ["1.1.1.1"]}], params["resource_records"])

    def test_params_for_backup_passthrough_on_existing_rr(self):
        provider = EdgeCenterProvider(
            "test_id", token="token", strict_supports=False
        )
        zone = Zone("unit.tests.", [])
        record = Record.new(
            zone,
            "",
            {
                "ttl": 300,
                "type": "A",
                "values": ["3.3.3.3"],
                "dynamic": {
                    "pools": {
                        "backup": {
                            "fallback": "other",
                            "values": [{"value": "3.3.3.3"}],
                        },
                        "other": {
                            "values": [
                                {"value": "4.3.3.3"},
                                {"value": "5.3.3.3"},
                            ]
                        },
                        "weight": {
                            "fallback": "backup",
                            "values": [
                                {"value": "3.3.3.3", "weight": 2},
                                {"value": "1.3.3.3", "weight": 5},
                            ],
                        },
                    },
                    "rules": [{"pool": "weight"}],
                },
                "octodns": {
                    "edgecenter": {
                        "resource_record_meta": [
                            {
                                "value": "3.3.3.3",
                                "meta": {"regions": ["ru-lug"]},
                            },
                            {
                                "value": "3.3.3.3",
                                "meta": {"notes": "backup passthrough"},
                            },
                        ]
                    }
                },
            },
            source=provider,
        )
        params = provider._params_for_A(record)
        matching = [
            rr
            for rr in params["resource_records"]
            if rr["content"] == ["3.3.3.3"]
        ]
        self.assertEqual(1, len(matching))
        self.assertTrue(matching[0]["meta"]["backup"])
        self.assertEqual(2, matching[0]["meta"]["weight"])
        self.assertEqual(["ru-lug"], matching[0]["meta"]["regions"])
        self.assertEqual("backup passthrough", matching[0]["meta"]["notes"])

    def test_params_for_backup_passthrough_new_rr(self):
        provider = EdgeCenterProvider(
            "test_id", token="token", strict_supports=False
        )
        zone = Zone("unit.tests.", [])
        record = Record.new(
            zone,
            "",
            {
                "ttl": 300,
                "type": "A",
                "values": ["1.1.1.1"],
                "dynamic": {
                    "pools": {
                        "backup": {
                            "fallback": "other",
                            "values": [{"value": "7.7.7.7"}],
                        },
                        "other": {
                            "values": [
                                {"value": "4.3.3.3"},
                                {"value": "5.3.3.3"},
                            ]
                        },
                        "weight": {
                            "fallback": "backup",
                            "values": [
                                {"value": "1.1.1.1", "weight": 5},
                                {"value": "2.2.2.2", "weight": 1},
                            ],
                        },
                    },
                    "rules": [{"pool": "weight"}],
                },
                "octodns": {
                    "edgecenter": {
                        "resource_record_meta": [
                            {
                                "value": "7.7.7.7",
                                "meta": {"regions": ["ru-don"]},
                            }
                        ]
                    }
                },
            },
            source=provider,
        )
        params = provider._params_for_A(record)
        backup_rr = next(
            rr
            for rr in params["resource_records"]
            if rr["content"] == ["7.7.7.7"]
        )
        self.assertTrue(backup_rr["meta"]["backup"])
        self.assertEqual(["ru-don"], backup_rr["meta"]["regions"])

    def test_data_for_dynamic_raises_when_no_pools(self):
        provider = EdgeCenterProvider("test_id", token="token")
        with self.assertRaises(RuntimeError):
            provider._data_for_dynamic(
                {
                    "resource_records": [
                        {"content": ["1.1.1.1"], "meta": {"countries": []}}
                    ]
                }
            )

    def test_extra_changes_dynamic_needs_update_failover(self):
        provider = EdgeCenterProvider("test_id", token="token")
        zone = Zone("unit.tests.", [])
        base = {
            "ttl": 300,
            "type": "A",
            "values": ["1.1.1.1"],
            "dynamic": {
                "pools": {
                    "weight": {"values": [{"value": "1.1.1.1", "weight": 1}]}
                },
                "rules": [{"pool": "weight"}],
            },
        }
        existing = Record.new(
            zone,
            "",
            {
                **base,
                "octodns": {
                    "healthcheck": {"port": 80, "protocol": "TCP"},
                    "edgecenter": {
                        "failover": {"frequency": 10, "timeout": 10}
                    },
                },
            },
            source=provider,
        )
        desired = Record.new(
            zone,
            "",
            {
                **base,
                "octodns": {
                    "healthcheck": {"port": 80, "protocol": "TCP"},
                    "edgecenter": {
                        "failover": {"frequency": 20, "timeout": 10}
                    },
                },
            },
            source=provider,
        )
        zone.add_record(existing)
        self.assertTrue(
            provider._extra_changes_dynamic_needs_update(zone, desired)
        )

    def test_extra_changes_dynamic_needs_update_passthrough(self):
        provider = EdgeCenterProvider("test_id", token="token")
        zone = Zone("unit.tests.", [])
        base = {
            "ttl": 300,
            "type": "A",
            "values": ["1.1.1.1"],
            "dynamic": {
                "pools": {
                    "weight": {"values": [{"value": "1.1.1.1", "weight": 1}]}
                },
                "rules": [{"pool": "weight"}],
            },
            "octodns": {
                "healthcheck": {"port": 80, "protocol": "TCP"},
                "edgecenter": {"failover": {"frequency": 10, "timeout": 10}},
            },
        }
        existing = Record.new(
            zone,
            "",
            {
                **base,
                "octodns": {
                    **base["octodns"],
                    "edgecenter": {
                        **base["octodns"]["edgecenter"],
                        "resource_record_meta": [
                            {
                                "value": "1.1.1.1",
                                "meta": {"regions": ["ru-lug"]},
                            }
                        ],
                    },
                },
            },
            source=provider,
        )
        desired = Record.new(zone, "", base, source=provider)
        zone.add_record(existing)
        self.assertTrue(
            provider._extra_changes_dynamic_needs_update(zone, desired)
        )

    def test_passthrough_meta_on_values_only_rr(self):
        provider = EdgeCenterProvider(
            "test_id", token="token", strict_supports=False
        )
        zone = Zone("unit.tests.", [])
        record = Record.new(
            zone,
            "",
            {
                "ttl": 300,
                "type": "A",
                "values": ["1.1.1.1", "2.2.2.2"],
                "dynamic": {
                    "pools": {"other": {"values": [{"value": "1.1.1.1"}]}},
                    "rules": [{"pool": "other"}],
                },
                "octodns": {
                    "edgecenter": {
                        "resource_record_meta": [
                            {
                                "value": "2.2.2.2",
                                "meta": {"regions": ["ru-lug", "ru-don"]},
                            }
                        ]
                    }
                },
            },
            source=provider,
        )
        params = provider._params_for_A(record)
        second_rr = next(
            rr
            for rr in params["resource_records"]
            if rr["content"] == ["2.2.2.2"]
        )
        self.assertEqual(["ru-lug", "ru-don"], second_rr["meta"]["regions"])


class TestEdgeCenterProviderWeighted(TestCase):
    expected = Zone("un.test.", [])
    source = YamlProvider(
        "test2", join(dirname(__file__), "config"), escaped_semicolons=False
    )
    source.populate(expected)

    weighted_shuffle_filters = [
        {"type": "weighted_shuffle"},
        {"type": "first_n", "limit": 1},
    ]

    def test_populate(self):
        provider = EdgeCenterProvider("test_id", token="token")

        # TC: 400 - Bad Request.
        with requests_mock() as mock:
            mock.get(ANY, status_code=400, text='{"error":"bad body"}')

            with self.assertRaises(EdgeCenterClientBadRequest) as ctx:
                zone = Zone("un.test.", [])
                provider.populate(zone)
            self.assertIn('"error":"bad body"', str(ctx.exception))

        # TC: No diffs == no changes
        with requests_mock() as mock:
            base = "https://api.edgecenter.ru/dns/v2/zones/un.test/rrsets"
            with open("tests/fixtures/edgecenter-no-changes-weight.json") as fh:
                mock.get(base, text=fh.read())

            zone = Zone("un.test.", [])
            provider.populate(zone)
            self.assertEqual(11, len(zone.records))
            self.assertEqual(
                {
                    "",
                    "00.img",
                    "01.img",
                    "02.img",
                    "03.img",
                    "04.img",
                    "o00.img",
                    "o01.img",
                    "o02.img",
                    "o03.img",
                    "o04.img",
                },
                {r.name for r in zone.records},
            )
            changes = self.expected.changes(zone, provider)
            self.assertEqual(0, len(changes))

        # TC: 1 create (dynamic) + 1 removed + 1 modified
        with requests_mock() as mock:
            base = "https://api.edgecenter.ru/dns/v2/zones/un.test/rrsets"
            with open("tests/fixtures/edgecenter-records-weighted.json") as fh:
                mock.get(base, text=fh.read())

            zone = Zone("un.test.", [])
            provider.populate(zone)
            self.assertEqual(11, len(zone.records))
            changes = self.expected.changes(zone, provider)
            self.assertEqual(3, len(changes))
            self.assertEqual(
                1, len([c for c in changes if isinstance(c, Create)])
            )
            self.assertEqual(
                1, len([c for c in changes if isinstance(c, Delete)])
            )
            self.assertEqual(
                1, len([c for c in changes if isinstance(c, Update)])
            )

        # TC: no pools can be built
        with requests_mock() as mock:
            base = "https://api.edgecenter.ru/dns/v2/zones/un.test/rrsets"
            mock.get(
                base,
                json={
                    "rrsets": [
                        {
                            "name": "un.test",
                            "type": "A",
                            "ttl": 60,
                            "filters": self.weighted_shuffle_filters,
                            "resource_records": [{"content": ["7.7.7.7"]}],
                        }
                    ]
                },
            )

            zone = Zone("un.test.", [])
            provider.populate(zone)
            self.assertEqual(1, len(zone.records))
            record = next(iter(zone.records))
            self.assertEqual("A", record._type)
            self.assertFalse(record.dynamic)
            self.assertEqual(["7.7.7.7"], record.values)

    def test_apply(self):
        provider = EdgeCenterProvider(
            "test_id", url="http://api", token="token", strict_supports=False
        )

        resp = Mock()
        resp.json = Mock()
        provider._client._request = Mock(return_value=resp)

        # TC: create dynamics
        provider._client._request.reset_mock()
        provider._client.zone_records = Mock(return_value=[])

        # Domain exists, we don't care about return
        resp.json.side_effect = ["{}"]

        wanted = Zone("un.test.", [])
        wanted.add_record(
            Record.new(
                wanted,
                "weight-simple",
                {
                    "ttl": 300,
                    "type": "A",
                    "value": "3.3.3.3",
                    "dynamic": {
                        "pools": {
                            "weight": {
                                "values": [
                                    {"value": "3.3.3.3", "weight": 2},
                                    {"value": "2.3.3.3", "weight": 1},
                                    {"value": "1.3.3.3", "weight": 5},
                                ]
                            }
                        },
                        "rules": [{"pool": "weight"}],
                    },
                },
            )
        )
        wanted.add_record(
            Record.new(
                wanted,
                "weight-cname-smpl",
                {
                    "ttl": 300,
                    "type": "CNAME",
                    "value": "eu.un.test.",
                    "dynamic": {
                        "pools": {
                            "weight": {
                                "values": [
                                    {"value": "ru-1.un.test.", "weight": 2},
                                    {"value": "ru-2.un.test.", "weight": 1},
                                    {"value": "eu.un.test.", "weight": 5},
                                ]
                            }
                        },
                        "rules": [{"pool": "weight"}],
                    },
                },
            )
        )

        plan = provider.plan(wanted)
        self.assertTrue(plan.exists)
        self.assertEqual(2, len(plan.changes))
        self.assertEqual(2, provider.apply(plan))

        provider._client._request.assert_has_calls(
            [
                call(
                    "POST",
                    "http://api/zones/un.test/weight-cname-smpl.un.test./CNAME",
                    data={
                        "ttl": 300,
                        "filters": self.weighted_shuffle_filters,
                        "resource_records": [
                            {"content": ["eu.un.test."], "meta": {"weight": 5}},
                            {
                                "content": ["ru-1.un.test."],
                                "meta": {"weight": 2},
                            },
                            {
                                "content": ["ru-2.un.test."],
                                "meta": {"weight": 1},
                            },
                        ],
                    },
                ),
                call(
                    "POST",
                    "http://api/zones/un.test/weight-simple.un.test./A",
                    data={
                        "ttl": 300,
                        "filters": self.weighted_shuffle_filters,
                        "resource_records": [
                            {"content": ["1.3.3.3"], "meta": {"weight": 5}},
                            {"content": ["2.3.3.3"], "meta": {"weight": 1}},
                            {"content": ["3.3.3.3"], "meta": {"weight": 2}},
                        ],
                    },
                ),
            ]
        )


class TestEdgeCenterProviderFailover(TestCase):
    expected = Zone("failover.test.", [])
    source = YamlProvider(
        "test_failover",
        join(dirname(__file__), "config"),
        escaped_semicolons=False,
    )
    source.populate(expected)

    def test_populate(self):
        provider = EdgeCenterProvider("test_id", token="token")

        # TC: 400 - Bad Request.
        with requests_mock() as mock:
            mock.get(ANY, status_code=400, text='{"error":"bad body"}')

            with self.assertRaises(EdgeCenterClientBadRequest) as ctx:
                zone = Zone("failover.test.", [])
                provider.populate(zone)
            self.assertIn('"error":"bad body"', str(ctx.exception))

        # TC: No diffs == no changes
        with requests_mock() as mock:
            base = "https://api.edgecenter.ru/dns/v2/zones/failover.test/rrsets"
            with open(
                "tests/fixtures/edgecenter-no-changes-failover.json"
            ) as fh:
                mock.get(base, text=fh.read())

            zone = Zone("failover.test.", [])
            provider.populate(zone)
            self.assertEqual(len(self.expected.records), len(zone.records))
            self.assertEqual(
                {r.name for r in self.expected.records},
                {r.name for r in zone.records},
            )
            changes = self.expected.changes(zone, provider)
            self.assertEqual(0, len(changes))

        # TC: 1 create (dynamic) + 1 removed + 1 modified (failover settings)
        with requests_mock() as mock:
            base = "https://api.edgecenter.ru/dns/v2/zones/failover.test/rrsets"
            with open("tests/fixtures/edgecenter-records-failover.json") as fh:
                mock.get(base, text=fh.read())

            zone = Zone("failover.test.", [])
            provider.populate(zone)
            self.assertEqual(len(self.expected.records), len(zone.records))
            changes = self.expected.changes(zone, provider)
            extra = provider._extra_changes(
                existing=self.expected, desired=zone, changes=changes
            )
            changes += extra
            self.assertEqual(3, len(changes))
            self.assertEqual(
                1, len([c for c in changes if isinstance(c, Create)])
            )
            self.assertEqual(
                1, len([c for c in changes if isinstance(c, Delete)])
            )
            self.assertEqual(
                1, len([c for c in changes if isinstance(c, Update)])
            )

        # TC: no pools can be built
        with requests_mock() as mock:
            base = "https://api.edgecenter.ru/dns/v2/zones/failover.test/rrsets"
            mock.get(
                base,
                json={
                    "rrsets": [
                        {
                            "name": "failover.test",
                            "type": "A",
                            "ttl": 60,
                            "filters": [
                                *provider.is_healthy_filters,
                                *provider.weighted_shuffle_filters,
                            ],
                            "resource_records": [{"content": ["7.7.7.7"]}],
                        }
                    ]
                },
            )

            zone = Zone("failover.test.", [])
            provider.populate(zone)
            self.assertEqual(1, len(zone.records))
            record = next(iter(zone.records))
            self.assertEqual("A", record._type)
            self.assertFalse(record.dynamic)
            self.assertEqual(["7.7.7.7"], record.values)

    def test_apply(self):
        provider = EdgeCenterProvider(
            "test_id", url="http://api", token="token", strict_supports=False
        )

        resp = Mock()
        resp.json = Mock()
        provider._client._request = Mock(return_value=resp)

        # TC: create dynamics
        provider._client._request.reset_mock()
        provider._client.zone_records = Mock(return_value=[])

        # Domain exists, we don't care about return
        resp.json.side_effect = ["{}"]

        wanted = Zone("failover.test.", [])

        # data for octodns.healthcheck
        tcp_base = {"port": 80, "protocol": "TCP"}
        udp_base = {"port": 80, "protocol": "UDP"}
        icmp_base = {"protocol": "ICMP"}
        http_base = {
            "port": 80,
            "protocol": "HTTP",
            "host": "test.com",
            "path": "/failover",
        }
        https_base = {
            "port": 443,
            "protocol": "HTTPS",
            "host": "test.com",
            "path": "/failover",
        }

        # data for octodns.edgecenter.failover
        common_additional = {"frequency": 10, "timeout": 10}
        http_additional = {
            "method": "GET",
            "tls": True,
            "http_status_code": 200,
            "verify": False,
        }

        failover_tcp_data = {
            "healthcheck": {**tcp_base},
            "edgecenter": {"failover": {**common_additional}},
        }
        failover_udp_data = {
            "healthcheck": {**udp_base},
            "edgecenter": {"failover": {**common_additional}},
        }
        failover_icmp_data = {
            "healthcheck": {**icmp_base},
            "edgecenter": {"failover": {**common_additional}},
        }
        failover_http_data = {
            "healthcheck": {**http_base},
            "edgecenter": {
                "failover": {**common_additional, **http_additional}
            },
        }
        failover_https_data = {
            "healthcheck": {**https_base},
            "edgecenter": {
                "failover": {**common_additional, **http_additional}
            },
        }

        failover_tcp_meta = {
            "failover": {
                **failover_tcp_data["healthcheck"],
                **failover_tcp_data["edgecenter"]["failover"],
            }
        }
        failover_udp_meta = {
            "failover": {
                **failover_udp_data["healthcheck"],
                **failover_udp_data["edgecenter"]["failover"],
            }
        }
        failover_icmp_meta = {
            "failover": {
                **failover_icmp_data["healthcheck"],
                **failover_icmp_data["edgecenter"]["failover"],
            }
        }
        failover_http_meta = {
            "failover": {
                **failover_http_data["healthcheck"],
                **failover_http_data["edgecenter"]["failover"],
                "url": failover_http_data["healthcheck"]["path"],
            }
        }
        _ = failover_http_meta["failover"].pop("path")
        failover_https_meta = {
            "failover": {
                **failover_https_data["healthcheck"],
                **failover_https_data["edgecenter"]["failover"],
                "url": failover_https_data["healthcheck"]["path"],
                "protocol": "HTTP",
            }
        }
        _ = failover_https_meta["failover"].pop("path")
        wanted.add_record(
            Record.new(
                wanted,
                "01-weight-simple",
                {
                    "ttl": 300,
                    "type": "A",
                    "value": "3.3.3.3",
                    "octodns": failover_tcp_data,
                    "dynamic": {
                        "pools": {
                            "weight": {
                                "values": [
                                    {"value": "3.3.3.3", "weight": 2},
                                    {"value": "2.3.3.3", "weight": 1},
                                    {"value": "1.3.3.3", "weight": 5},
                                ]
                            }
                        },
                        "rules": [{"pool": "weight"}],
                    },
                },
            )
        )
        wanted.add_record(
            Record.new(
                wanted,
                "02-cname-simple",
                {
                    "ttl": 300,
                    "type": "CNAME",
                    "value": "eu.failover.test.",
                    "octodns": failover_udp_data,
                    "dynamic": {
                        "pools": {
                            "weight": {
                                "values": [
                                    {"value": "eu.failover.test.", "weight": 5},
                                    {
                                        "value": "ru-1.failover.test.",
                                        "weight": 2,
                                    },
                                    {
                                        "value": "ru-2.failover.test.",
                                        "weight": 1,
                                    },
                                ]
                            }
                        },
                        "rules": [{"pool": "weight"}],
                    },
                },
            )
        )
        wanted.add_record(
            Record.new(
                wanted,
                "03-weight-other-simple",
                {
                    "ttl": 300,
                    "type": "A",
                    "value": "3.3.3.3",
                    "octodns": failover_icmp_data,
                    "dynamic": {
                        "pools": {
                            "other": {
                                "values": [
                                    {"value": "6.3.3.3"},
                                    {"value": "5.3.3.3"},
                                    {"value": "4.3.3.3"},
                                ]
                            },
                            "weight": {
                                "fallback": "other",
                                "values": [
                                    {"value": "3.3.3.3", "weight": 2},
                                    {"value": "2.3.3.3", "weight": 1},
                                    {"value": "1.3.3.3", "weight": 5},
                                ],
                            },
                        },
                        "rules": [{"pool": "weight"}],
                    },
                },
            )
        )
        wanted.add_record(
            Record.new(
                wanted,
                "04-weight-other-backup-simple",
                {
                    "ttl": 300,
                    "type": "A",
                    "value": "3.3.3.3",
                    "octodns": failover_http_data,
                    "dynamic": {
                        "pools": {
                            "backup": {
                                "fallback": "other",
                                "values": [
                                    {"value": "3.3.3.3"},
                                    {"value": "7.3.3.3"},
                                    {"value": "8.3.3.3"},
                                ],
                            },
                            "other": {
                                "values": [
                                    {"value": "6.3.3.3"},
                                    {"value": "5.3.3.3"},
                                    {"value": "4.3.3.3"},
                                ]
                            },
                            "weight": {
                                "fallback": "backup",
                                "values": [
                                    {"value": "3.3.3.3", "weight": 2},
                                    {"value": "2.3.3.3", "weight": 1},
                                    {"value": "1.3.3.3", "weight": 5},
                                ],
                            },
                        },
                        "rules": [{"pool": "weight"}],
                    },
                },
            )
        )
        wanted.add_record(
            Record.new(
                wanted,
                "05-weight-other-backup-default-simple",
                {
                    "ttl": 300,
                    "type": "A",
                    "value": "9.3.3.3",
                    "octodns": failover_https_data,
                    "dynamic": {
                        "pools": {
                            "backup": {
                                "fallback": "other",
                                "values": [
                                    {"value": "3.3.3.3"},
                                    {"value": "7.3.3.3"},
                                    {"value": "8.3.3.3"},
                                ],
                            },
                            "other": {
                                "values": [
                                    {"value": "6.3.3.3"},
                                    {"value": "5.3.3.3"},
                                    {"value": "4.3.3.3"},
                                ]
                            },
                            "weight": {
                                "fallback": "backup",
                                "values": [
                                    {"value": "3.3.3.3", "weight": 2},
                                    {"value": "2.3.3.3", "weight": 1},
                                    {"value": "1.3.3.3", "weight": 5},
                                ],
                            },
                        },
                        "rules": [{"pool": "weight"}],
                    },
                },
            )
        )

        plan = provider.plan(wanted)
        self.assertTrue(plan.exists)
        self.assertEqual(5, len(plan.changes))
        self.assertEqual(5, provider.apply(plan))

        provider._client._request.assert_has_calls(
            [
                call('GET', 'http://api/zones/failover.test'),
                call(
                    "POST",
                    "http://api/zones/failover.test/01-weight-simple.failover.test./A",
                    data={
                        "ttl": 300,
                        "filters": [
                            *provider.is_healthy_filters,
                            *provider.weighted_shuffle_filters,
                        ],
                        "meta": failover_tcp_meta,
                        "resource_records": [
                            {"content": ["1.3.3.3"], "meta": {"weight": 5}},
                            {"content": ["2.3.3.3"], "meta": {"weight": 1}},
                            {"content": ["3.3.3.3"], "meta": {"weight": 2}},
                        ],
                    },
                ),
                call(
                    "POST",
                    "http://api/zones/failover.test/02-cname-simple.failover.test./CNAME",
                    data={
                        "ttl": 300,
                        "filters": [
                            *provider.is_healthy_filters,
                            *provider.weighted_shuffle_filters,
                        ],
                        "meta": failover_udp_meta,
                        "resource_records": [
                            {
                                "content": ["eu.failover.test."],
                                "meta": {"weight": 5},
                            },
                            {
                                "content": ["ru-1.failover.test."],
                                "meta": {"weight": 2},
                            },
                            {
                                "content": ["ru-2.failover.test."],
                                "meta": {"weight": 1},
                            },
                        ],
                    },
                ),
                call(
                    "POST",
                    "http://api/zones/failover.test/03-weight-other-simple.failover.test./A",
                    data={
                        "ttl": 300,
                        "filters": [
                            *provider.is_healthy_filters,
                            *provider.weighted_shuffle_filters,
                        ],
                        "meta": failover_icmp_meta,
                        "resource_records": [
                            {"content": ["1.3.3.3"], "meta": {"weight": 5}},
                            {"content": ["2.3.3.3"], "meta": {"weight": 1}},
                            {"content": ["3.3.3.3"], "meta": {"weight": 2}},
                            {"content": ["4.3.3.3"], "meta": {"default": True}},
                            {"content": ["5.3.3.3"], "meta": {"default": True}},
                            {"content": ["6.3.3.3"], "meta": {"default": True}},
                        ],
                    },
                ),
                call(
                    "POST",
                    "http://api/zones/failover.test/04-weight-other-backup-simple.failover.test./A",
                    data={
                        "ttl": 300,
                        "filters": [
                            *provider.is_healthy_filters,
                            *provider.weighted_shuffle_filters,
                        ],
                        "meta": failover_http_meta,
                        "resource_records": [
                            {"content": ["1.3.3.3"], "meta": {"weight": 5}},
                            {"content": ["2.3.3.3"], "meta": {"weight": 1}},
                            {
                                "content": ["3.3.3.3"],
                                "meta": {"backup": True, "weight": 2},
                            },
                            {"content": ["4.3.3.3"], "meta": {"default": True}},
                            {"content": ["5.3.3.3"], "meta": {"default": True}},
                            {"content": ["6.3.3.3"], "meta": {"default": True}},
                            {"content": ["7.3.3.3"], "meta": {"backup": True}},
                            {"content": ["8.3.3.3"], "meta": {"backup": True}},
                        ],
                    },
                ),
                call(
                    "POST",
                    "http://api/zones/failover.test/05-weight-other-backup-default-simple.failover.test./A",
                    data={
                        "ttl": 300,
                        "filters": [
                            *provider.is_healthy_filters,
                            *provider.weighted_shuffle_filters,
                        ],
                        "meta": failover_https_meta,
                        "resource_records": [
                            {"content": ["1.3.3.3"], "meta": {"weight": 5}},
                            {"content": ["2.3.3.3"], "meta": {"weight": 1}},
                            {
                                "content": ["3.3.3.3"],
                                "meta": {"backup": True, "weight": 2},
                            },
                            {"content": ["4.3.3.3"], "meta": {"default": True}},
                            {"content": ["5.3.3.3"], "meta": {"default": True}},
                            {"content": ["6.3.3.3"], "meta": {"default": True}},
                            {"content": ["7.3.3.3"], "meta": {"backup": True}},
                            {"content": ["8.3.3.3"], "meta": {"backup": True}},
                            {"content": ["9.3.3.3"]},
                        ],
                    },
                ),
            ]
        )


class TestEdgeCenterProviderUnmanaged(TestCase):
    LIVE = {
        'name': 'www.unit.tests',
        'type': 'A',
        'ttl': 300,
        'filters': [
            {'type': 'weighted_shuffle'},
            {'type': 'first_n', 'limit': 1},
        ],
        'resource_records': [{'content': ['1.1.1.1'], 'meta': {'weight': 1}}],
    }

    def _provider(self):
        provider = EdgeCenterProvider('test', token='token')
        provider._client.zone_records = Mock(return_value=[self.LIVE])
        provider._client._request = Mock()
        return provider

    def _desired(self, octodns):
        # the passthrough meta is only picked up by _extra_changes
        data = {
            'ttl': 300,
            'type': 'A',
            'value': '1.1.1.1',
            'dynamic': {
                'pools': {
                    'weight': {'values': [{'value': '1.1.1.1', 'weight': 1}]}
                },
                'rules': [{'pool': 'weight'}],
            },
            'octodns': {
                'edgecenter': {
                    'resource_record_meta': [
                        {'value': '1.1.1.1', 'meta': {'notes': 'x'}}
                    ]
                },
                **octodns,
            },
        }
        zone = Zone('unit.tests.', [])
        zone.add_record(Record.new(zone, 'www', data))
        return zone

    def _assert_updates(self, provider, octodns):
        plan = provider.plan(self._desired(octodns))
        self.assertEqual(
            [('Update', 'www')],
            [(c.__class__.__name__, c.record.name) for c in plan.changes],
        )
        provider.apply(plan)
        self.assertEqual(
            'PUT', provider._client._request.call_args_list[-1].args[0]
        )

    @with_managed_by()
    def test_extra_changes_unmanaged(self):
        for octodns in UNMANAGED:
            with self.subTest(octodns=octodns):
                self.assertIsNone(self._provider().plan(self._desired(octodns)))

    @with_managed_by()
    def test_extra_changes_managed(self):
        for octodns in ({}, {'included': ['test']}):
            with self.subTest(octodns=octodns):
                self._assert_updates(self._provider(), octodns)

    @without_managed_by()
    def test_extra_changes_old_core(self):
        for octodns in UNMANAGED:
            with self.subTest(octodns=octodns):
                provider = self._provider()
                desired = self._desired(octodns)
                existing = Zone('unit.tests.', [])
                provider.populate(existing)
                extras = provider._extra_changes(existing, desired, [])
                self.assertEqual(['www'], [c.record.name for c in extras])
