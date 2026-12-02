"""
See the NOTICE file distributed with this work for additional information
regarding copyright ownership.


Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at
http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
"""

from __future__ import annotations
from contextlib import asynccontextmanager
from dataclasses import dataclass
from email.message import Message
from pathlib import Path as OsPath
from typing import Optional, Tuple, List
from typing_extensions import Annotated
from urllib.request import parse_http_list
import base64
import binascii
import json
import logging
import os
import re
import resource

from cachetools import LFUCache
from fastapi import FastAPI, Header, HTTPException, Request, Path, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse
from indexed_zstd import IndexedZstdFile
from pydantic import BeforeValidator, Field, HttpUrl
from prometheus_fastapi_instrumentator import Instrumentator
from starlette.config import Config
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import (
    FileResponse,
    JSONResponse,
    PlainTextResponse,
    StreamingResponse,
)
import tkrzw
import uvicorn

from refget.models import (
    Alias,
    Metadata,
    Metadata1,
    Organization,
    Refget,
    RefgetServiceInfo,
    ServiceType,
)


class FHCache(LFUCache):
    def popitem(self):
        filename, file = super().popitem()
        file.close()
        return filename, file


@dataclass(frozen=True)
class SequenceRecord:
    path: str
    offset: int
    length: int
    name: str
    md5: str
    is_circular: bool
    aliases_json: str | None


# Refget server implementation
# This conforms to Refget API Specification v2.0.0

################################################################################
# Globals and config
################################################################################
# If a file named .env is present, take env variables from it
CONFFILE = ".env"
if OsPath(CONFFILE).is_file():
    config = Config(CONFFILE)
else:
    config = Config(None)

INDEXDBPATH = config("INDEXDBPATH", default="/www/unit/data/indexdb.tkh")
if not OsPath(INDEXDBPATH).is_file():
    raise SystemExit(
        f"Error: Index DB file not found: {INDEXDBPATH}. Please set the env variable INDEXDBPATH to the right path."
    )

SEQPATH = config("SEQPATH", default="/www/unit/data/")
if not OsPath(SEQPATH).is_dir():
    raise SystemExit(
        f"Error: Data file directory not found: {SEQPATH}. Please set the env variable SEQPATH to the right path."
    )

# Number of filehandles that this app may keep open to read the compressed data
# files. There will be some more open file handles for STDIN, STDOUT, STDERR and
# the indexdb. There might be more associated with Python, nginx or loggers.
softlimit, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
MAX_OPEN_FILEHANDLES = softlimit - 24

# This cache stores opened file handles with the associated IndexedZstdFile
# object. It will store up to MAX_OPEN_FILEHANDLES and automatically evict the
# least frequently used ones when that limit is reached.
CACHE = FHCache(maxsize=MAX_OPEN_FILEHANDLES)

# Index database
DB = tkrzw.DBM()
DB.Open(
    INDEXDBPATH, False, no_create=True, no_wait=True, truncate=False, dbm="HashDBM"
).OrDie()

# Maximum number of uncompressed bytes to read per loop iteration.
CHUNKSIZE = 128 * 1024

# Version of this app. This is not the protocol version
SERVICEVERSION = "1.0.2"

# Refget media types
REFGET_MEDIA_TYPE = "text/vnd.ga4gh.refget.v2.0.0+plain; charset=us-ascii"
REFGET_JSON_MEDIA_TYPE = "application/vnd.ga4gh.refget.v2.0.0+json; charset=us-ascii"
MAX_COORDINATE = (2**32) - 1
SEQUENCE_RESPONSES: dict[int | str, dict] = {
    400: {"description": "Malformed coordinates or Range header"},
    404: {"description": "Sequence ID not found"},
    406: {"description": "Requested media type is not supported"},
    416: {"description": "Requested interval is not satisfiable"},
    "4XX": {"description": "Other client error"},
}
JSON_RESPONSES: dict[int | str, dict] = {
    406: SEQUENCE_RESPONSES[406],
    "4XX": SEQUENCE_RESPONSES["4XX"],
}
METADATA_RESPONSES = {404: SEQUENCE_RESPONSES[404], **JSON_RESPONSES}


def validate_coordinate(value: object) -> int:
    """Parse an unsigned 32-bit integer without accepting numeric coercions."""
    if not isinstance(value, str) or re.fullmatch(r"[0-9]+", value) is None:
        raise ValueError("Coordinate must be an unsigned integer")
    return int(value)


Coordinate = Annotated[
    int, Field(ge=0, le=MAX_COORDINATE), BeforeValidator(validate_coordinate)
]
Accept = Annotated[list[str] | None, Header()]


class RefgetSequenceResponse(PlainTextResponse):
    media_type = REFGET_MEDIA_TYPE


class RefgetJSONResponse(JSONResponse):
    media_type = REFGET_JSON_MEDIA_TYPE

    def render(self, content: object) -> bytes:
        return json.dumps(
            content, ensure_ascii=True, allow_nan=False, separators=(",", ":")
        ).encode("ascii")

MOUNTPATH = config("MOUNTPATH", default="/")
DEBUG: bool = config("DEBUG", cast=bool, default=False)
ROOT_PATH = "" if MOUNTPATH == "/" else MOUNTPATH.rstrip("/")

LOG = logging.getLogger()

LOGLEVELSTR = config("LOGLEVEL", default="INFO")
if DEBUG:
    LOGLEVEL = logging.DEBUG
elif LOGLEVELSTR:
    LOGLEVEL = logging.getLevelName(LOGLEVELSTR)
else:
    LOGLEVEL = logging.INFO


################################################################################
# FastAPI app config
################################################################################


# Configure loggers on startup
@asynccontextmanager
async def lifespan(app: FastAPI):
    global LOG
    LOG = logging.getLogger("uvicorn")
    LOG.setLevel(logging.INFO)
    LOG.info("Setting log level to: %s", logging.getLevelName(LOGLEVEL))

    for logger in ["uvicorn", "uvicorn.access", "uvicorn.error"]:
        logging.getLogger(logger).setLevel(LOGLEVEL)

    LOG.info("Logging configured. Refget version %s starting.", SERVICEVERSION)

    yield


app = FastAPI(
    description=(
        "System for retrieving sequence and metadata concerning a reference sequence"
        " object by hash identifiers"
    ),
    version=SERVICEVERSION,
    title="Refget API server",
    contact={
        "name": "EMBL-EBI Genomics Technology Infrastructure",
        "email": "helpdesk@ensembl.org",
        "url": "https://www.ensembl.org/data/refget",
    },
    root_path=ROOT_PATH,
    redoc_url=None,
    lifespan=lifespan,
)


@app.exception_handler(RequestValidationError)
async def request_validation_exception_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    """Refget reports malformed request parameters as 400, rather than 422."""
    return RefgetJSONResponse(
        status_code=400, content={"detail": jsonable_encoder(exc.errors())}
    )


@app.exception_handler(HTTPException)
async def refget_http_exception_handler(
    request: Request, exc: HTTPException
) -> JSONResponse:
    return RefgetJSONResponse(
        {"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers
    )


################################################################################
# Middleware
################################################################################
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    # allow_credentials=False is the default if origin is *, but better be explicit
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Accept-Ranges", "Content-Range"],
)

Instrumentator(excluded_handlers=["/metrics"]).instrument(
    app,
    latency_lowr_buckets=(
        0.01,
        0.025,
        0.05,
        0.1,
        0.25,
        0.5,
        1,
        1.25,
        1.5,
        1.75,
        2,
        2.5,
        5,
        10,
        30,
    ),
).expose(app, include_in_schema=False)


################################################################################
# Helper methods / functions
################################################################################


def require_acceptable_media_type(
    accept: list[str] | None, media_type: str, generic_type: str
) -> None:
    """Accept the Refget media type, its generic alias, or a matching wildcard."""
    if accept is None:
        return

    canonical_type = media_type.split(";", 1)[0]
    specificity = {
        "*/*": 0,
        generic_type.split("/", 1)[0] + "/*": 1,
        generic_type: 2,
        canonical_type: 2,
    }
    best_match = (-1, 0, 0.0)
    for item in parse_http_list(",".join(accept)):
        message = Message()
        message["Content-Type"] = item
        if not (parsed := message.get_params()):
            continue
        media_range, *parameters = parsed
        rank = specificity.get(media_range[0].lower())
        if rank is None:
            continue

        matched_parameters = 0
        quality: float | None = 1.0
        for name, value in parameters:
            if name == "q":
                if not isinstance(value, str) or not re.fullmatch(
                    r"(?:0(?:\.[0-9]{0,3})?|1(?:\.0{0,3})?)", value
                ):
                    quality = 0.0
                else:
                    quality = float(value)
                break
            if (
                name != "charset"
                or not isinstance(value, str)
                or value.lower() != "us-ascii"
            ):
                quality = None
                break
            matched_parameters += 1
        if quality is not None:
            best_match = max(best_match, (rank, matched_parameters, quality))

    if best_match[2] == 0:
        raise HTTPException(
            status_code=406,
            detail="Requested media type is not supported",
            headers={"Vary": "Accept"},
        )


async def multi_read_zstd(file: IndexedZstdFile, requests: List[Tuple[int, int]]):
    """
    Read multiple regions from from zst compressed file in chunks, yield uncompressed data.

    Parameters
    ----------
    file : IndexedZstdFile
        zst compressed file to read

    requests : List[Tuple[int,int]]
        Each tuple represents where to start to read the compressed zst from and
        length of the read. Both expressed in uncompressed positions

    Returns
    -------
    Yields uncompressed chunks as they are read. Requests are concatenated as a
    single stream
    """
    for request in requests:
        start, length = request
        async for data in read_zstd(file, start, length):
            yield data


async def read_zstd(file: IndexedZstdFile, start: int, length: int):
    """
    Read from zst compressed file in chunks, yield uncompressed data.

    Parameters
    ----------
    file : IndexedZstdFile
        zst compressed file to read

    start : int
        Starting position to read from

    length : int
        Length of the read

    Returns
    -------
    Yields uncompressed chunks as they are read
    """
    LOG.debug("read_zstd: file=%s start=%s length=%s", file.name, start, length)

    chunkstart = 0
    while chunkstart < length:
        try:
            file.seek(start + chunkstart)
            readlen = CHUNKSIZE
            if length - chunkstart < CHUNKSIZE:
                readlen = length - chunkstart
            data = file.read(readlen)
            if len(data) != readlen:
                LOG.error(
                    (
                        "Short read for: file=%s start=%s length=%s. "
                        "Client may have received partial data"
                    ),
                    file.name,
                    start,
                    length,
                )
                # This is a streaming request. A 200 OK header has already been
                # sent, so there is no way of sending a 500 now. This is the best we
                # can do.
                yield "\n\nIO error. Sequence truncated.\n"
                break

            chunkstart += readlen
        except Exception as exc:
            LOG.error(
                (
                    "Error reading sequence data: file=%s start=%s length=%s. "
                    "Client may have received partial data"
                ),
                file.name,
                start,
                length,
                exc_info=exc,
            )
            # Same as above, this is the best we can do.
            # can do.
            yield "\n\nIO error. Sequence truncated.\n"
            break

        yield data


def get_record(qid: str) -> SequenceRecord:
    """Look up a TRUNC512 digest in the index database."""
    record_b = DB.Get(qid.encode())

    if record_b is None:
        LOG.info("ID not found: %s", qid)
        raise HTTPException(status_code=404, detail="Sequence ID not found")
    record = record_b.decode("utf-8")
    fields = record.split("\t", maxsplit=6)
    if len(fields) < 5:
        LOG.error("Invalid record in index DB. qid=%s record=%s", qid, record)
        raise HTTPException(status_code=500, detail="Internal DB error")

    path, offset, length, name, md5 = fields[:5]
    return SequenceRecord(
        path=path,
        offset=int(offset),
        length=int(length),
        name=name,
        md5=md5,
        is_circular=len(fields) > 5 and fields[5].strip() == "1",
        aliases_json=fields[6] if len(fields) > 6 else None,
    )


def parse_range(range_raw_line: str) -> tuple[int | None, int | None]:
    """Parse one inclusive byte Range, with an optional end or suffix length."""
    matches = re.fullmatch(
        r"bytes=([0-9]*)-([0-9]*)", range_raw_line.strip(" \t"), re.IGNORECASE
    )
    if matches is None or not any(matches.groups()):
        LOG.info("Client sent invalid range header: %s", range_raw_line)
        raise HTTPException(status_code=400, detail="Invalid 'Range' header")

    try:
        start = int(matches[1].lstrip("0") or "0") if matches[1] else None
        end = int(matches[2].lstrip("0") or "0") if matches[2] else None
    except ValueError as error:
        raise HTTPException(status_code=400, detail="Invalid 'Range' header") from error

    return start, end


def resolve_range(
    start: int | None, end: int | None, length: int
) -> tuple[int, int]:
    """Resolve an inclusive byte Range to in-bounds half-open coordinates."""
    if start is None and end is not None and end > 0 and length > 0:
        return max(0, length - end), length
    if start is None or start >= length or (end is not None and end >= length):
        LOG.info("Client sent byte range outside sequence bounds: %s-%s", start, end)
        raise HTTPException(status_code=400, detail="Byte range is outside the sequence")
    if end is None:
        return start, length
    if end < start:
        raise HTTPException(status_code=416, detail="Byte range has start > end")
    return start, end + 1


_is_hex = re.compile("^[0-9a-fA-F]+$").search


def id_to_sha(qid: str) -> str | None:
    """
    Return a sha (TRUNC512) type query. If given an MD5 query id, will do a
    lookup for the SHA id.
    """

    namespace = None
    if ":" in qid:
        prefix, qid = qid.split(":", maxsplit=1)
        namespace = prefix.lower()

    if namespace in (None, "trunc512") and len(qid) == 48 and _is_hex(qid):
        return qid.lower()
    if namespace in (None, "md5") and len(qid) == 32 and _is_hex(qid):
        record = DB.Get(qid.lower().encode())
        return record.decode("utf-8") if record is not None else None
    if namespace in (None, "ga4gh") and len(qid) in (32, 35):
        return ga4gh_to_sha(qid)

    return None


def ga4gh_to_sha(qid: str):
    """
    Turns ga4gh type digest into truncated sha 512 (TRUNC512) type. Assumes no
    namespace.
    """
    base64_data = qid.replace("SQ.", "")
    try:
        sha_bin = base64.urlsafe_b64decode(base64_data)
    except (binascii.Error, ValueError):
        LOG.info("Client query with invalid b64 in ga4gh ID: %s", qid)
        return None
    return sha_bin.hex()


def sha_to_ga4gh(sha_txt: str):
    """
    Turns truncated sha 512 (TRUNC512) type digest into ga4gh type. Does not add
    a namespace.
    """
    sha_bin = bytes.fromhex(sha_txt)
    sha_b64_b = base64.urlsafe_b64encode(sha_bin)
    sha_b64 = sha_b64_b.decode("utf-8")
    return f"SQ.{sha_b64}"


################################################################################
# App logic
################################################################################
@app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
async def root(request: Request):
    """
    Return HTML for the index page.
    """

    root_path = request.scope.get("root_path") or "/"
    root_path = root_path.rstrip("/")
    doc_path = "/".join((root_path, "docs"))

    return HTMLResponse(f"""
        <html>
            <head>
                <title>Refget Server</title>
            </head>
            <body>
                <h1>Refget Server</h1>

                This server offers reference sequence data according to the <b>Refget</b> protocol.

                <ul>
                    <li>
                        <a href="{doc_path}">API documentation</a>
                    </li>
                </ul>
            </body>
        </html>
        """)


# Serve the favicon
@app.api_route("/favicon.ico", methods=["GET", "HEAD"], include_in_schema=False)
async def favicon():
    """
    Return a FileResponse for the favicon.
    """

    path = OsPath(OsPath(__file__).parent, "favicon.ico")
    return FileResponse(path)


# service-info
@app.get(
    "/sequence/service-info",
    response_model=RefgetServiceInfo,
    response_class=RefgetJSONResponse,
    responses=JSON_RESPONSES,
    tags=["Service info"],
)
@app.head(
    "/sequence/service-info",
    response_model=RefgetServiceInfo,
    response_class=RefgetJSONResponse,
    responses=JSON_RESPONSES,
    tags=["Service info"],
)
async def service_info(response: Response, accept: Accept = None) -> RefgetServiceInfo:
    """
    Retrieve a RefgetServiceInfo describing the features this API deployment supports.
    """
    require_acceptable_media_type(accept, REFGET_JSON_MEDIA_TYPE, "application/json")
    response.headers["Vary"] = "Accept"
    return RefgetServiceInfo(
        refget=Refget(
            circular_supported=True,
            algorithms=["md5", "ga4gh", "trunc512"],
            identifier_types=[],
        ),
        id="refget.infra.ebi.ac.uk",
        name="Refget server",
        type=ServiceType(group="org.ga4gh", artifact="refget", version="2.0.0"),
        organization=Organization(
            name="EMBL-EBI", url=HttpUrl(url="https://ebi.ac.uk")
        ),
        version=SERVICEVERSION,
    )


# sequence retrieval
@app.get(
    "/sequence/{qid}",
    response_model=str,
    response_class=RefgetSequenceResponse,
    responses={
        **SEQUENCE_RESPONSES,
        206: {
            "description": "Partial sequence returned for a byte Range",
            "content": {REFGET_MEDIA_TYPE: {"schema": {"type": "string"}}},
            "headers": {"Content-Range": {"schema": {"type": "string"}}},
        },
    },
    tags=["Sequence retrieval"],
)
@app.head(
    "/sequence/{qid}",
    response_model=str,
    response_class=RefgetSequenceResponse,
    responses=SEQUENCE_RESPONSES,
    tags=["Sequence retrieval"],
)
@app.options(
    "/sequence/{qid}",
    response_model=str,
    responses=SEQUENCE_RESPONSES,
    tags=["Sequence retrieval"],
)
async def sequence(
    request: Request,
    qid: str = Path(
        ...,
        description="Query identifier. MD5, truncated SHA512 and ga4gh identifiers are accepted",
        openapi_examples={
            "MD5": {
                "summary": "MD5",
                "description": "An MD5 query ID.",
                "value": "091c2d0c6fb2a0b381797e22f2b05b47",
            },
            "SHA512": {
                "summary": "SHA512",
                "description": "A truncated SHA512 query ID.",
                "value": "9ebae97fdd0133e9eb93e7036901fc08d0e6ca763931a0d6",
            },
            "GA4GH": {
                "summary": "GA4GH",
                "description": "An GA4GH / refget query ID.",
                "value": "SQ.nrrpf90BM-nrk-cDaQH8CNDmynY5MaDW",
            },
        },
    ),
    start: Optional[Coordinate] = None,
    end: Optional[Coordinate] = None,
    range_header: Optional[str] = Header(None, alias="Range"),
    accept: Accept = None,
) -> StreamingResponse | PlainTextResponse:
    """
    Fetch and return sequence data for an identifier.
    """

    LOG.debug(
        "Query: qid=%s, start=%s, end=%s, range_header=%s",
        qid,
        start,
        end,
        range_header,
    )
    # 400: bad request
    # 406 Not Acceptable
    # 416 Range Not Satisfiable
    # 501: not implemented

    query_slice = start is not None or end is not None
    byte_range = None
    if request.method == "GET" and range_header is not None:
        if query_slice:
            LOG.info("Invalid client query with range and start/end")
            raise HTTPException(
                status_code=400,
                detail="Range request and start/end parameters are mutually exclusive",
            )
        byte_range = parse_range(range_header)
    if request.method != "OPTIONS":
        require_acceptable_media_type(accept, REFGET_MEDIA_TYPE, "text/plain")

    sha_id = id_to_sha(qid)
    if sha_id is None:
        LOG.info("ID not found: %s", qid)
        raise HTTPException(status_code=404, detail="Sequence ID not found")

    # Fetch data
    record = get_record(sha_id)
    seqstart, seqlength = record.offset, record.length

    headers = {"Accept-Ranges": "none" if query_slice else "bytes", "Vary": "Accept"}
    status_code = 200
    if byte_range is not None:
        start, end = resolve_range(*byte_range, seqlength)
        if start != 0 or end != seqlength:
            status_code = 206
            headers["Content-Range"] = f"bytes {start}-{end - 1}/{seqlength}"
            headers["Content-Length"] = str(end - start)

    if start is None:
        start = 0
    if start > seqlength:
        LOG.info("Invalid client query with start > end of sequence")
        # Should be 422, but spec forces 400
        raise HTTPException(
            status_code=400, detail="Requested start is beyond end of sequence"
        )

    if end is None:
        end = seqlength

    # Validate the identifier and coordinate bounds before returning an empty range.
    if end > seqlength:
        raise HTTPException(
            status_code=416,
            detail="Requested end is beyond end of sequence",
        )

    # Refget encodes circular locations as start > end i.e. range goes through the
    # ori. Since sequences are held linear we split region into two requests
    #
    # 1). start to sequence length
    # 2). 0 to end
    if start > end:
        if not record.is_circular:
            raise HTTPException(
                status_code=416,
                detail="Requested range is not satisfiable for a linear sequence",
            )

        regions = [((seqstart + start), (seqlength - start))]
        # End of 0 is a no-op
        if end != 0:
            regions.append((seqstart, end))
        total_seqlength = sum(region[1] for region in regions)
    else:
        total_seqlength = end - start
        regions = [(seqstart + start, total_seqlength)]

    if total_seqlength == 0:
        return RefgetSequenceResponse("", headers=headers)

    if request.method == "HEAD":
        headers["Content-Length"] = str(total_seqlength)
        return RefgetSequenceResponse(
            content=None,
            status_code=status_code,
            headers=headers,
        )
    if request.method == "OPTIONS":
        return PlainTextResponse(
            content=None,
            headers={"allow": "OPTIONS, GET, HEAD"},
        )

    filename = os.path.join(SEQPATH, record.path)

    if filename in CACHE:
        filehandle = CACHE[filename]
    else:
        if not OsPath(filename).is_file():
            LOG.error("File not found: %s", filename)
            raise HTTPException(
                status_code=500, detail="Internal error. Data not found"
            )

        try:
            filehandle = IndexedZstdFile(filename)
        except Exception as exc:
            LOG.error(
                "Error creating IndexedZstdFile for file: %s", filename, exc_info=exc
            )
            raise HTTPException(status_code=500, detail="Internal error. Bad data")
        CACHE[filename] = filehandle

    if len(regions) > 1:
        content = multi_read_zstd(filehandle, regions)
    else:
        start, length = regions[0]
        content = read_zstd(filehandle, start, length)

    return StreamingResponse(
        content, status_code=status_code, headers=headers, media_type=REFGET_MEDIA_TYPE
    )


# sequence metadata
@app.get(
    "/sequence/{qid}/metadata",
    response_model=Metadata,
    response_class=RefgetJSONResponse,
    responses=METADATA_RESPONSES,
    tags=["Sequence metadata"],
)
@app.head(
    "/sequence/{qid}/metadata",
    response_model=Metadata,
    response_class=RefgetJSONResponse,
    responses=METADATA_RESPONSES,
    tags=["Sequence metadata"],
)
async def metadata(qid: str, response: Response, accept: Accept = None) -> Metadata:
    """
    Return aliases, length and available hash types for a query hash.
    """

    require_acceptable_media_type(accept, REFGET_JSON_MEDIA_TYPE, "application/json")
    response.headers["Vary"] = "Accept"
    sha_id = id_to_sha(qid)
    if sha_id is None:
        LOG.info("ID not found: %s", qid)
        raise HTTPException(status_code=404, detail="Sequence ID not found")

    record = get_record(sha_id)
    names = json.loads(record.aliases_json) if record.aliases_json else [record.name]

    return Metadata(
        metadata=Metadata1(
            id=qid,
            md5=record.md5,
            trunc512=sha_id,
            ga4gh=sha_to_ga4gh(sha_id),
            length=record.length,
            aliases=[
                Alias(alias=name, naming_authority="ensembl")
                for name in names
                if name and name != "No data"
            ],
        )
    )


if __name__ == "__main__":
    uvicorn.run(app, log_config="logconfig.yaml")
