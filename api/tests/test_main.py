# See the NOTICE file distributed with this work for additional information
# regarding copyright ownership.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import os
import refget
import logging
import hashlib
import json
import shutil
import pytest
import tkrzw
from dataclasses import replace
from importlib import reload

os.environ["INDEXDBPATH"] = "./testdata/indexdb.tkh"
os.environ["SEQPATH"] = "./testdata/"

from fastapi.testclient import TestClient
from refget.main import app


client = TestClient(app)


@pytest.fixture(scope="module", autouse=True)
def index_with_circular_chromosome(tmp_path_factory):
    """Add topology to a copy of the legacy fixture index."""
    path = tmp_path_factory.mktemp("index") / "indexdb.tkh"
    shutil.copyfile(refget.main.INDEXDBPATH, path)
    db = tkrzw.DBM()
    db.Open(str(path), True, dbm="HashDBM").OrDie()
    key = db.Get(b"482a2b04485ec8c4b5f4eaba2c2002da")
    record = db.Get(key).split(b"\t")
    names = [record[3].decode("utf-8"), "circular-reference-é"]
    fields = [*record[:5], b"1", json.dumps(names).encode("ascii")]
    db.Set(key, b"\t".join(fields)).OrDie()
    db.Close().OrDie()
    db.Open(str(path), False, dbm="HashDBM").OrDie()
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(refget.main, "DB", db)
        yield
    db.Close().OrDie()


def checklog(caplog, level, match, loggername=None):
    assert any(
        record.levelname == level
        and match in record.message
        and (loggername is None or record.name == loggername)
        for record in caplog.records
    )


def test_lifecycle(caplog):
    with TestClient(app) as client:
        response = client.get("/")
        assert response.status_code == 200
        checklog(caplog, "INFO", "Logging configured. Refget version", "uvicorn")


def test_read_main():
    response = client.get("/")
    assert response.status_code == 200
    response = client.get("/favicon.ico")
    assert response.status_code == 200
    response = client.get("/sequence/service-info")
    assert response.status_code == 200
    assert response.json() == {
        "contactUrl": None,
        "createdAt": None,
        "description": None,
        "documentationUrl": None,
        "environment": None,
        "id": "refget.infra.ebi.ac.uk",
        "name": "Refget server",
        "organization": {"name": "EMBL-EBI", "url": "https://ebi.ac.uk/"},
        "refget": {
            "algorithms": ["md5", "ga4gh", "trunc512"],
            "circular_supported": True,
            "identifier_types": [],
            "subsequence_limit": None,
        },
        "type": {"artifact": "refget", "group": "org.ga4gh", "version": "2.0.0"},
        "updatedAt": None,
        "version": refget.main.SERVICEVERSION,
    }


# Test reading a full sequence
# test seq is the (single) e.coli chromosome, length 4_641_652. Data:
# Chromosome  482a2b04485ec8c4b5f4eaba2c2002da    3638c7b68436818772d9156401904a51106257bc69fbc652        4641652
def test_read_seq(caplog):
    caplog.set_level(logging.INFO)

    response = client.get("/sequence/482a2b04485ec8c4b5f4eaba2c2002da")
    assert response.status_code == 200
    assert len(response.text) == 4641652

    # Random small peptide:
    # ACO59992        0b49cb6558b97aea58066cbb482c6790        024d0fa06f5ef897aad15f9bf6553aaf2664e178e1b5adc0                21

    # Get with SHA
    response = client.get("/sequence/024d0fa06f5ef897aad15f9bf6553aaf2664e178e1b5adc0")
    assert response.status_code == 200
    assert len(response.text) == 21

    # Get with wrong SHA
    response = client.get("/sequence/024d0fa06f5ef897aad15f9bf6553aaf2664e178e1b5adc1")
    assert response.status_code == 404
    checklog(caplog, "INFO", "ID not found")

    # Get with MD5
    response = client.get("/sequence/0b49cb6558b97aea58066cbb482c6790")
    assert response.status_code == 200
    assert len(response.text) == 21

    # Get with wrong MD5
    response = client.get("/sequence/0b49cb6558b97aea58066cbb482c6791")
    assert response.status_code == 404
    checklog(caplog, "INFO", "ID not found")

    # Get with wrong string
    response = client.get("/sequence/sugar")
    assert response.status_code == 404
    checklog(caplog, "INFO", "ID not found")

    # Get with wrong string of length 33, will result in b64 decode attempt
    response = client.get("/sequence/012345678901234567890123456789123")
    assert response.status_code == 404
    checklog(caplog, "INFO", "ID not found")

    response = client.get("/sequence/SQ.Ak0PoG9e-Jeq0V-b9lU6ryZk4Xjhta3A")
    assert response.status_code == 200
    assert len(response.text) == 21

    response = client.get("/sequence/Ak0PoG9e-Jeq0V-b9lU6ryZk4Xjhta3A")
    assert response.status_code == 200
    assert len(response.text) == 21


@pytest.mark.parametrize(
    "identifier",
    [
        "MD5:0B49CB6558B97AEA58066CBB482C6790",
        "trunc512:024D0FA06F5EF897AAD15F9BF6553AAF2664E178E1B5ADC0",
        "ga4gh:SQ.Ak0PoG9e-Jeq0V-b9lU6ryZk4Xjhta3A",
    ],
)
def test_checksum_prefix_preserves_lookup(identifier):
    bare = client.get("/sequence/0b49cb6558b97aea58066cbb482c6790")
    response = client.get(f"/sequence/{identifier}")
    assert response.status_code == 200
    assert response.content == bare.content


# Test reading parts of a sequence with query parameters or the range header
def test_read_range(caplog):
    caplog.set_level(logging.INFO)

    # normal range get
    response = client.get(
        "/sequence/482a2b04485ec8c4b5f4eaba2c2002da",
        headers={"Range": "bytes=0-39"},
    )
    assert response.status_code == 206
    assert response.headers["content-range"] == "bytes 0-39/4641652"
    assert response.headers["content-length"] == "40"
    assert "content-encoding" not in response.headers
    assert len(response.text) == 40
    assert response.text == "AGCTTTTCATTCTGACTGCAACGGGCAATATGTCTCTGTG"

    # range start after end of region
    response = client.get(
        "/sequence/482a2b04485ec8c4b5f4eaba2c2002da",
        headers={"Range": "bytes=5000000-"},
    )
    assert response.status_code == 400
    checklog(caplog, "INFO", "Client sent byte range outside sequence bounds")

    # get with open end
    response = client.get(
        "/sequence/482a2b04485ec8c4b5f4eaba2c2002da",
        headers={"Range": "bytes=4641600-"},
    )
    assert response.status_code == 206
    assert response.headers["content-range"] == "bytes 4641600-4641651/4641652"
    assert len(response.text) == 52
    assert response.text == "TGATATTGAAAAAAATATCACCAAATAAAAAACGCCTTAGTAAGTATTTTTC"

    # get single char
    response = client.get(
        "/sequence/482a2b04485ec8c4b5f4eaba2c2002da",
        headers={"Range": "bytes=0-0"},
    )
    assert response.status_code == 206
    assert len(response.text) == 1
    assert response.text == "A"

    # get two chars
    response = client.get(
        "/sequence/482a2b04485ec8c4b5f4eaba2c2002da",
        headers={"Range": "bytes=0-1"},
    )
    assert response.status_code == 206
    assert len(response.text) == 2
    assert response.text == "AG"

    # bad range spec
    response = client.get(
        "/sequence/482a2b04485ec8c4b5f4eaba2c2002da",
        headers={"Range": "chars=5000000-"},
    )
    assert response.status_code == 400
    checklog(caplog, "INFO", "Client sent invalid range header")

    # suffix range
    response = client.get(
        "/sequence/482a2b04485ec8c4b5f4eaba2c2002da",
        headers={"Range": "bytes=-5"},
    )
    assert response.status_code == 206
    assert response.headers["content-range"] == "bytes 4641647-4641651/4641652"
    assert response.text == "TTTTC"

    # legal but not supported
    response = client.get(
        "/sequence/482a2b04485ec8c4b5f4eaba2c2002da",
        headers={"Range": "bytes=5-10, 15-20, 25-"},
    )
    assert response.status_code == 400
    checklog(caplog, "INFO", "Client sent invalid range header")

    # bad range spec
    response = client.get(
        "/sequence/482a2b04485ec8c4b5f4eaba2c2002da",
        headers={"Range": "chars=5000000-"},
    )
    assert response.status_code == 400
    checklog(caplog, "INFO", "Client sent invalid range header")

    # bad range spec
    response = client.get(
        "/sequence/482a2b04485ec8c4b5f4eaba2c2002da",
        headers={"Range": "bytes=str"},
    )
    assert response.status_code == 400
    checklog(caplog, "INFO", "Client sent invalid range header")

    # bad range spec
    response = client.get(
        "/sequence/482a2b04485ec8c4b5f4eaba2c2002da",
        headers={"Range": "bytes=str-"},
    )
    assert response.status_code == 400
    checklog(caplog, "INFO", "Client sent invalid range header")

    # bad range spec
    response = client.get(
        "/sequence/482a2b04485ec8c4b5f4eaba2c2002da",
        headers={"Range": "bytes=99-str"},
    )
    assert response.status_code == 400
    checklog(caplog, "INFO", "Client sent invalid range header")

    # range start after end of region
    response = client.get(
        "/sequence/482a2b04485ec8c4b5f4eaba2c2002da",
        headers={"Range": "bytes=5000000-"},
    )
    assert response.status_code == 400
    checklog(caplog, "INFO", "Client sent byte range outside sequence bounds")

    # Set both range header and query params, status 400 as per spec
    response = client.get(
        "/sequence/482a2b04485ec8c4b5f4eaba2c2002da",
        params={"start": 0, "end": 10},
        headers={"Range": "bytes=0-39"},
    )
    assert response.status_code == 400
    checklog(caplog, "INFO", "Invalid client query with range and start/end")

    # Read part of sequence starting from 0
    response = client.get(
        "/sequence/482a2b04485ec8c4b5f4eaba2c2002da",
        params={"start": 0, "end": 10},
    )
    assert response.status_code == 200
    assert len(response.text) == 10
    assert response.text == "AGCTTTTCAT"
    assert response.headers["accept-ranges"] == "none"

    # Read part of sequence starting from 1
    response = client.get(
        "/sequence/482a2b04485ec8c4b5f4eaba2c2002da",
        params={"start": "1", "end": "10"},
    )
    assert response.status_code == 200
    assert len(response.text) == 9
    assert response.text == "GCTTTTCAT"

    # Fetch circulcar region
    response = client.get(
        "/sequence/482a2b04485ec8c4b5f4eaba2c2002da",
        params={"start": 4641642, "end": 10},
    )
    assert response.text == "AGTATTTTTCAGCTTTTCAT"
    assert len(response.text) == 20
    assert response.status_code == 200

    # Fetch circulcar region with end at 0
    response = client.get(
        "/sequence/482a2b04485ec8c4b5f4eaba2c2002da",
        params={"start": 4641642, "end": 0},
    )
    assert response.text == "AGTATTTTTC"
    assert len(response.text) == 10
    assert response.status_code == 200

    # Even with circular regions, no negative indices
    response = client.get(
        "/sequence/482a2b04485ec8c4b5f4eaba2c2002da",
        params={"start": -10, "end": 0},
    )
    assert response.status_code == 400

    # Circular regions can not be fetched with a range header
    response = client.get(
        "/sequence/482a2b04485ec8c4b5f4eaba2c2002da",
        headers={"Range": "bytes=4641642-10"},
    )
    assert response.status_code == 416

    # A range header with open end on a circular region should fetch up until
    # the end
    response = client.get(
        "/sequence/482a2b04485ec8c4b5f4eaba2c2002da",
        headers={"Range": "bytes=4641642-"},
    )
    assert response.text == "AGTATTTTTC"
    assert len(response.text) == 10
    assert response.status_code == 206

    # Fetch with start and end outside sequence
    response = client.get(
        "/sequence/0b49cb6558b97aea58066cbb482c6790",
        params={"start": 400, "end": 410},
    )
    assert response.status_code == 400

    # Legal fetch that omits start. Will fetch from 0
    response = client.get(
        "/sequence/0b49cb6558b97aea58066cbb482c6790",
        params={"end": 10},
    )
    assert response.status_code == 200
    assert len(response.text) == 10
    assert response.text == "MKYINCVYNI"

    # Fetch from start=10 to end
    response = client.get(
        "/sequence/0b49cb6558b97aea58066cbb482c6790",
        params={"start": 10},
    )
    assert response.status_code == 200
    assert len(response.text) == 11
    assert response.text == "NYKLKPHSHYK"

    # Verify MD5 checksum of full sequence matches ID
    response = client.get(
        "/sequence/0b49cb6558b97aea58066cbb482c6790",
    )
    assert response.status_code == 200
    assert len(response.text) == 21
    assert (
        hashlib.md5(response.text.encode("utf-8")).hexdigest()
        == "0b49cb6558b97aea58066cbb482c6790"
    )


@pytest.mark.parametrize(
    ("params", "expected_length"),
    [
        ({"start": 4641103, "end": 240}, 789),
        ({"start": 4640704, "end": 4641652}, 948),
        ({"end": 240}, 240),
    ],
)
def test_circular_ranges_across_origin(params, expected_length):
    sequence_id = "482a2b04485ec8c4b5f4eaba2c2002da"
    sequence_length = 4641652
    start = params.get("start", 0)
    end = params["end"]

    response = client.get(f"/sequence/{sequence_id}", params=params)

    assert response.status_code == 200
    assert len(response.text) == expected_length

    if start > end:
        tail = client.get(
            f"/sequence/{sequence_id}",
            params={"start": start, "end": sequence_length},
        )
        head = client.get(
            f"/sequence/{sequence_id}", params={"start": 0, "end": end}
        )
        assert response.text == tail.text + head.text


def test_circular_end_beyond_sequence_returns_416():
    response = client.get(
        "/sequence/482a2b04485ec8c4b5f4eaba2c2002da",
        params={"start": 4641103, "end": 4641892},
    )
    assert response.status_code == 416


@pytest.mark.parametrize(
    ("coordinate", "value"),
    [
        ("start", "-1"),
        ("end", "-1"),
        ("start", "1.5"),
        ("end", "1.0"),
        ("start", "abc"),
        ("end", "4294967296"),
    ],
)
def test_malformed_coordinates_return_400(coordinate, value):
    response = client.get(
        "/sequence/0b49cb6558b97aea58066cbb482c6790",
        params={coordinate: value},
    )
    assert response.status_code == 400


def test_range_end_exceeding_uint32_parses_without_a_query_coordinate_limit():
    byte_range = refget.main.parse_range("bytes=4294967296-4294967296")
    assert refget.main.resolve_range(*byte_range, 4294967298) == (4294967296, 4294967297)


@pytest.mark.parametrize("range_header", ["bytes=21-", "bytes=19-21", "bytes=-0"])
def test_range_outside_sequence_returns_400(range_header):
    response = client.get(
        "/sequence/0b49cb6558b97aea58066cbb482c6790",
        headers={"Range": range_header},
    )
    assert response.status_code == 400


def test_adjacent_reversed_range_returns_416():
    response = client.get(
        "/sequence/0b49cb6558b97aea58066cbb482c6790",
        headers={"Range": "bytes=10-9"},
    )
    assert response.status_code == 416


@pytest.mark.parametrize("range_header", ["bytes=0-20", "bytes=-30"])
def test_range_covering_entire_sequence_returns_200(range_header):
    response = client.get(
        "/sequence/0b49cb6558b97aea58066cbb482c6790",
        headers={"Range": range_header},
    )
    assert response.status_code == 200
    assert "content-range" not in response.headers
    assert len(response.content) == 21


@pytest.mark.parametrize("range_header", ["bytes=0-1", ""])
def test_explicit_zero_coordinate_conflicts_with_range_header(range_header):
    response = client.get(
        "/sequence/0b49cb6558b97aea58066cbb482c6790",
        params={"start": 0},
        headers={"Range": range_header},
    )
    assert response.status_code == 400


@pytest.mark.parametrize(
    ("method", "params", "range_header", "expected_length"),
    [
        ("HEAD", {}, "bytes=0-1", 21),
        ("HEAD", {"start": 5}, "invalid", 16),
        ("OPTIONS", {}, "invalid", 0),
    ],
)
def test_non_get_requests_ignore_range(method, params, range_header, expected_length):
    response = client.request(
        method,
        "/sequence/0b49cb6558b97aea58066cbb482c6790",
        params=params,
        headers={"Range": range_header},
    )
    assert response.status_code == 200
    assert response.content == b""
    assert "content-range" not in response.headers
    assert int(response.headers["content-length"]) == expected_length


def test_unknown_identifier_is_checked_before_empty_range():
    response = client.get(
        "/sequence/00000000000000000000000000000000",
        params={"start": 10, "end": 10},
    )
    assert response.status_code == 404


def test_equal_coordinates_at_sequence_boundary_return_empty_sequence():
    response = client.get(
        "/sequence/0b49cb6558b97aea58066cbb482c6790",
        params={"start": 21, "end": 21},
    )
    assert response.status_code == 200
    assert response.text == ""


def test_start_beyond_sequence_returns_400():
    response = client.get(
        "/sequence/0b49cb6558b97aea58066cbb482c6790",
        params={"start": 22},
    )
    assert response.status_code == 400


@pytest.mark.parametrize(
    "params",
    [
        {"start": 0, "end": 22},
        {"start": 10, "end": 5},
    ],
)
def test_unsatisfiable_linear_ranges_return_416(params):
    response = client.get(
        "/sequence/0b49cb6558b97aea58066cbb482c6790", params=params
    )
    assert response.status_code == 416


def test_read_meta():
    response = client.get("/sequence/482a2b04485ec8c4b5f4eaba2c2002da/metadata")
    assert response.status_code == 200
    assert response.content.isascii()
    assert response.json() == {
        "metadata": {
            "aliases": [
                {"alias": "Chromosome", "naming_authority": "ensembl"},
                {"alias": "circular-reference-é", "naming_authority": "ensembl"},
            ],
            "ga4gh": "SQ.NjjHtoQ2gYdy2RVkAZBKURBiV7xp-8ZS",
            "id": "482a2b04485ec8c4b5f4eaba2c2002da",
            "length": 4641652,
            "md5": "482a2b04485ec8c4b5f4eaba2c2002da",
            "trunc512": "3638c7b68436818772d9156401904a51106257bc69fbc652",
        }
    }

    response = client.get(
        "/sequence/024d0fa06f5ef897aad15f9bf6553aaf2664e178e1b5adc0/metadata"
    )
    assert response.status_code == 200
    assert response.json() == {
        "metadata": {
            "aliases": [{"alias": "ACO59992", "naming_authority": "ensembl"}],
            "ga4gh": "SQ.Ak0PoG9e-Jeq0V-b9lU6ryZk4Xjhta3A",
            "id": "024d0fa06f5ef897aad15f9bf6553aaf2664e178e1b5adc0",
            "length": 21,
            "md5": "0b49cb6558b97aea58066cbb482c6790",
            "trunc512": "024d0fa06f5ef897aad15f9bf6553aaf2664e178e1b5adc0",
        }
    }

    # non-existant ID
    response = client.get(
        "/sequence/024d0fa06f5ef897aad15f9bf6553aaf2664e178e1b5adc1/metadata"
    )
    assert response.status_code == 404


@pytest.mark.parametrize(
    ("name", "aliases_json"),
    [("", None), ("No data", None), ("ACO59992", "[]"), ("No data", '["", "No data"]')],
)
def test_metadata_returns_empty_alias_list(monkeypatch, name, aliases_json):
    sequence_id = "024d0fa06f5ef897aad15f9bf6553aaf2664e178e1b5adc0"
    record = replace(
        refget.main.get_record(sequence_id), name=name, aliases_json=aliases_json
    )
    monkeypatch.setattr(refget.main, "get_record", lambda _: record)

    response = client.get(f"/sequence/{sequence_id}/metadata")

    assert response.status_code == 200
    assert response.json()["metadata"]["aliases"] == []


@pytest.mark.parametrize(
    ("path", "media_type", "accept"),
    [
        (
            "/sequence/0b49cb6558b97aea58066cbb482c6790",
            refget.main.REFGET_MEDIA_TYPE,
            "text/plain",
        ),
        (
            "/sequence/0b49cb6558b97aea58066cbb482c6790",
            refget.main.REFGET_MEDIA_TYPE,
            'text/vnd.ga4gh.refget.v2.0.0+plain; charset="US-ASCII"',
        ),
        (
            "/sequence/0b49cb6558b97aea58066cbb482c6790/metadata",
            refget.main.REFGET_JSON_MEDIA_TYPE,
            "application/json",
        ),
        (
            "/sequence/service-info",
            refget.main.REFGET_JSON_MEDIA_TYPE,
            "application/vnd.ga4gh.refget.v2.0.0+json",
        ),
        (
            "/sequence/service-info",
            refget.main.REFGET_JSON_MEDIA_TYPE,
            "text/plain, application/*;q=0.5",
        ),
    ],
)
def test_refget_media_types(path, media_type, accept):
    response = client.get(path, headers={"Accept": accept})
    assert response.status_code == 200
    assert response.headers["content-type"] == media_type
    assert response.headers["vary"] == "Accept"


@pytest.mark.parametrize(
    ("path", "accept"),
    [
        ("/sequence/0b49cb6558b97aea58066cbb482c6790", "application/json"),
        ("/sequence/0b49cb6558b97aea58066cbb482c6790", "text/plain;q=0, */*"),
        (
            "/sequence/0b49cb6558b97aea58066cbb482c6790/metadata",
            "application/json; charset=iso-8859-1",
        ),
        ("/sequence/service-info", "text/plain"),
    ],
)
def test_unsupported_accept_returns_406(path, accept):
    response = client.get(path, headers={"Accept": accept})
    assert response.status_code == 406
    assert response.headers["content-type"] == refget.main.REFGET_JSON_MEDIA_TYPE
    assert response.headers["vary"] == "Accept"


def test_startup():
    os.environ["INDEXDBPATH"] = "./testdata/no-db"
    os.environ["SEQPATH"] = "./testdata/"

    with pytest.raises(SystemExit):
        reload(refget.main)

    os.environ["INDEXDBPATH"] = "./testdata/indexdb.tkh"
    os.environ["SEQPATH"] = "./no-data"
    with pytest.raises(SystemExit):
        reload(refget.main)
