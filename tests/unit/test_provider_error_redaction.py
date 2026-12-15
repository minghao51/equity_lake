"""Provider fetch failures must never serialize credentials into anything an operator reads.

Security contract: a Finnhub/StockTwits API key, the vendor base URL, and the raw provider
message must be absent from *everything the operator can look at* — the rendered structured
log stream (through the production ``setup_structured_logging`` config, including the retry
line that ``core.retry`` emits through the logger bound at import time), stdout/stderr, and
the ``str()``/``repr()``/formatted traceback of any exception that escapes.

Only boundaries are faked: the network (``httpx.MockTransport``), the vendor payload, config
environment variables, and the source RPM knob (the production default is unthrottled, so the
real ``sources.base.throttle`` limiter runs and returns immediately). ``equity_lake.*`` code —
request building, ``raise_for_status``, the shared tenacity seam, redaction helpers — is never
patched, so these tests exercise the paths that actually leak.
"""

import importlib
import logging
import re
import traceback
from collections.abc import Callable, Iterator
from datetime import date
from threading import Lock
from types import ModuleType
from typing import Any

import httpx
import pytest
import structlog

from equity_lake.core.logging import setup_structured_logging
from equity_lake.core.rate_limit import reset_limiters
from equity_lake.core.settings import get_settings

fetch_items_parallel = importlib.import_module("equity_lake.ingestion.parallel").fetch_items_parallel
analyst_source = importlib.import_module("equity_lake.sources.analyst_ratings")
news_source = importlib.import_module("equity_lake.sources.news")
sentiment_source = importlib.import_module("equity_lake.sources.sentiment")
stocktwits_source = importlib.import_module("equity_lake.sources.stocktwits")
transcript_source = importlib.import_module("equity_lake.sources.transcripts")
AnalystRatingFetcher = analyst_source.AnalystRatingFetcher
EarningsTranscriptFetcher = transcript_source.EarningsTranscriptFetcher
FinnhubNewsFetcher = news_source.FinnhubNewsFetcher
FinnhubSocialSentimentFetcher = sentiment_source.FinnhubSocialSentimentFetcher
StockTwitsFetcher = stocktwits_source.StockTwitsFetcher

_WIRE_LOGGERS = ("httpx", "httpcore", "urllib3", "requests")
_RESPONSE_TYPE_WARNING = re.compile(r'"?response_type"?[=:]\s*"?dict')
_RETRY_ATTEMPT = re.compile(r'"attempt":\s*(\d+)')
_RETRY_EVENT = '"retrying"'


@pytest.fixture
def vendor_transport(monkeypatch: pytest.MonkeyPatch) -> Callable[[Callable[[httpx.Request], httpx.Response]], list[httpx.Request]]:
    """Run the real ``httpx.Client`` against a ``MockTransport`` and record every request.

    Only the network is faked: request building, parameter encoding, ``raise_for_status``
    and ``response.json()`` all execute as in production, so the credential genuinely
    travels inside the request URL.
    """

    def _install(responder: Callable[[httpx.Request], httpx.Response]) -> list[httpx.Request]:
        requests: list[httpx.Request] = []

        def _handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return responder(request)

        transport = httpx.MockTransport(_handler)
        real_client_init = httpx.Client.__init__

        def _init(self: httpx.Client, *args: Any, **kwargs: Any) -> None:
            kwargs["transport"] = transport
            kwargs["trust_env"] = False
            real_client_init(self, *args, **kwargs)

        monkeypatch.setattr(httpx.Client, "__init__", _init)
        return requests

    return _install


@pytest.fixture
def rendered_operator_output(caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]) -> Iterator[Callable[[], str]]:
    """Capture what an operator would actually read, rendered by the production config.

    ``setup_structured_logging`` routes structlog through stdlib logging and pins the
    ``httpx``/``httpcore`` wire loggers to WARNING. Both sinks are joined because the
    assertion is "the token is nowhere the operator looks", not "it is in one handler".
    """
    saved_config = structlog.get_config()
    saved_levels = {name: logging.getLogger(name).level for name in _WIRE_LOGGERS}
    saved_root_level = logging.getLogger().level
    caplog.set_level(logging.DEBUG)
    setup_structured_logging(level="DEBUG", json_output=True)

    def _render() -> str:
        captured = capsys.readouterr()
        return "\n".join((caplog.text, captured.out, captured.err))

    try:
        yield _render
    finally:
        structlog.configure(**saved_config)
        for name, level in saved_levels.items():
            logging.getLogger(name).setLevel(level)
        logging.getLogger().setLevel(saved_root_level)


@pytest.fixture
def unthrottled_sources(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Let the *real* ``sources.base.throttle`` run with the production default (no wait).

    The limiter is not mocked away: with no RPM configured it is consulted on every
    attempt and returns immediately, which is exactly the shipped default. The two
    RPM knobs are pinned rather than read back from the fetcher, so an ambient
    ``EQUITY_SOURCES__*`` variable in a developer shell cannot make a fetch block.
    """
    sources = get_settings().sources
    monkeypatch.setattr(sources, "default_rpm", None)
    monkeypatch.setattr(sources, "rpm_overrides", {})
    reset_limiters()
    try:
        yield
    finally:
        reset_limiters()


@pytest.mark.parametrize(
    ("source_module", "fetcher_type", "expected_event"),
    [
        (news_source, FinnhubNewsFetcher, "finnhub_news_request_failed"),
        (sentiment_source, FinnhubSocialSentimentFetcher, "finnhub_sentiment_request_failed"),
    ],
)
def test_finnhub_request_error_renders_only_safe_diagnostics(
    source_module: ModuleType,
    fetcher_type: type[Any],
    expected_event: str,
    unthrottled_sources: None,
    vendor_transport: Callable[[Callable[[httpx.Request], httpx.Response]], list[httpx.Request]],
    rendered_operator_output: Callable[[], str],
) -> None:
    """A provider 503 must stay diagnosable (type + status) without the credential.

    The vendor URL is the credential: ``token=<key>`` rides in the query string, so a
    single ``error=str(exc)`` renders it for the operator. Drive the public ``fetch``
    and read the *rendered* log, which a ``patch(<module>.logger)`` cannot see.
    """
    secret = "synthetic-finnhub-token-unique"

    requests = vendor_transport(lambda request: httpx.Response(503, request=request))

    fetcher = fetcher_type(api_key=secret, tickers=["AAPL"], retry_attempts=1, retry_delay=0)
    result = fetcher.fetch(date(2024, 1, 2))

    assert result.is_empty()
    assert len(requests) == 1, "one attempt fetcher: a 503 is retried only up to the attempt budget"
    assert requests[0].url.params["token"] == secret
    assert requests[0].url.params["symbol"] == "AAPL"

    output = rendered_operator_output()
    # Positive control: the safe diagnostic really rendered, with type and status only.
    assert expected_event in output
    assert '"error_type": "TransientError"' in output
    assert '"status_code": 503' in output
    assert '"ticker": "AAPL"' in output
    # ...and nothing replayable followed it.
    assert secret not in output
    assert source_module.FINNHUB_BASE_URL not in output
    assert "token=" not in output
    assert "503 Service Unavailable" not in output


def test_finnhub_json_error_is_redacted_through_parallel_fetch(
    unthrottled_sources: None,
    vendor_transport: Callable[[Callable[[httpx.Request], httpx.Response]], list[httpx.Request]],
    rendered_operator_output: Callable[[], str],
) -> None:
    """A vendor body whose parse error echoes the credentialed URL must not reach the operator.

    ``JsonErrorResponse.json`` raises a ``ValueError`` whose message embeds the request URL
    (the shape a gateway that mirrors the request produces). The per-ticker handler owns
    that error, so the parallel seam's own ``fetch_item_failed`` line — which renders
    ``str(exc)`` — must never fire either.
    """
    secret = "synthetic-finnhub-json-token-unique"
    endpoint = f"{news_source.FINNHUB_BASE_URL}/company-news"

    class JsonErrorResponse(httpx.Response):
        def json(self, **kwargs: Any) -> Any:
            raise ValueError(f"synthetic JSON parse failure at {self.request.url}")

    requests = vendor_transport(lambda request: JsonErrorResponse(200, request=request))

    fetcher = FinnhubNewsFetcher(api_key=secret, tickers=["AAPL", "MSFT"], retry_attempts=1, retry_delay=0, max_workers=2)
    result = fetcher.fetch(date(2024, 1, 2))

    assert result.is_empty()
    assert len(requests) == 2
    assert all(str(request.url).startswith(endpoint) for request in requests)
    assert all(request.url.params["token"] == secret for request in requests)

    output = rendered_operator_output()
    # Positive control: both tickers' failures rendered, once each, with safe fields.
    assert output.count("finnhub_news_request_failed") == 2
    assert '"error_type": "ValueError"' in output
    assert '"status_code": 200' in output
    assert "fetch_item_failed" not in output, "the per-ticker handler owns this error; the parallel seam must stay silent"
    # ...and the credential, endpoint, and vendor text stayed out.
    assert secret not in output
    assert endpoint not in output
    assert "synthetic JSON parse failure" not in output
    assert "token=" not in output


@pytest.mark.parametrize(
    ("failure", "expected_error_type", "expected_status_code"),
    [("status", "HTTPStatusError", 503), ("json", "ValueError", 200)],
)
def test_analyst_rating_fetch_redacts_request_errors_through_parallel_seam(
    failure: str,
    expected_error_type: str,
    expected_status_code: int,
    unthrottled_sources: None,
    vendor_transport: Callable[[Callable[[httpx.Request], httpx.Response]], list[httpx.Request]],
    rendered_operator_output: Callable[[], str],
) -> None:
    """Both failure classes keep the type and status and drop the message, per ticker.

    The fetcher's own ``_AnalystRequestError``/``_TransientAnalystRequestError`` retain
    only bounded fields; this asserts that what the *rendered* stream shows matches that
    promise, driven through the real parallel seam.
    """
    secret = "synthetic-analyst-token-unique"

    class JsonErrorResponse(httpx.Response):
        def json(self, **kwargs: Any) -> Any:
            raise ValueError(f"synthetic JSON parse failure at {self.request.url}")

    def _respond(request: httpx.Request) -> httpx.Response:
        if failure == "json":
            return JsonErrorResponse(200, request=request)
        return httpx.Response(503, request=request)

    requests = vendor_transport(_respond)

    def fetch_for_ticker(ticker: str, trading_date: date) -> Any:
        fetcher = AnalystRatingFetcher(api_key=secret, tickers=[ticker], retry_attempts=1, retry_delay=0)
        return fetcher.fetch(trading_date).to_dicts()

    result = fetch_items_parallel(["AAPL", "MSFT"], fetch_for_ticker, date(2024, 1, 2), max_workers=2)

    assert result == []
    assert len(requests) == 2
    assert all(request.url.params["token"] == secret for request in requests)
    assert all(request.url.path.endswith("/stock/recommendation") for request in requests), (
        "the first endpoint fails, so the second is never requested"
    )

    output = rendered_operator_output()
    # Positive control: one safe diagnostic per ticker.
    assert output.count("analyst_rating_request_failed") == 2
    assert f'"error_type": "{expected_error_type}"' in output
    assert f'"status_code": {expected_status_code}' in output
    assert "fetch_item_failed" not in output
    # ...and no credential, URL, or vendor message.
    assert secret not in output
    assert analyst_source.FINNHUB_BASE_URL not in output
    assert f"/stock/recommendation?symbol=AAPL&token={secret}" not in output
    assert f"/stock/recommendation?symbol=MSFT&token={secret}" not in output
    assert "synthetic JSON parse failure" not in output
    assert "token=" not in output


def test_analyst_rating_shape_error_logs_safe_response_type_via_parallel_seam(
    vendor_transport: Callable[[Callable[[httpx.Request], httpx.Response]], list[httpx.Request]],
    rendered_operator_output: Callable[[], str],
) -> None:
    """A 200 carrying the wrong shape must warn, per ticker, with the type and nothing else.

    The vendor drift itself is harmless; the risk is the log line that describes it.
    Assert the outcome — empty result, one safe diagnostic per ticker, no credential
    anywhere rendered — rather than counting event names.
    """
    secret = "synthetic-analyst-shape-token-unique"

    def _unexpected_shape(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, request=request, json={"unexpected": "shape"})

    requests = vendor_transport(_unexpected_shape)

    def fetch_for_ticker(ticker: str, trading_date: date) -> Any:
        fetcher = AnalystRatingFetcher(api_key=secret, tickers=[ticker], retry_attempts=1, retry_delay=0)
        return fetcher.fetch(trading_date).to_dicts()

    result = fetch_items_parallel(["AAPL", "MSFT"], fetch_for_ticker, date(2024, 1, 2), max_workers=2)

    assert result == []
    assert len(requests) == 4 and all(secret in str(request.url) for request in requests)

    output = rendered_operator_output()
    # Positive control: the warning rendered with the response *type* — one per ticker.
    assert len(_RESPONSE_TYPE_WARNING.findall(output)) == 2
    assert secret not in output
    assert analyst_source.FINNHUB_BASE_URL not in output


def test_analyst_normalization_failure_renders_no_credential_anywhere(
    vendor_transport: Callable[[Callable[[httpx.Request], httpx.Response]], list[httpx.Request]],
    rendered_operator_output: Callable[[], str],
) -> None:
    """A credential-bearing normalization exception must not reach the operator.

    Real failure, no mocks of our code: the price-target answer is a nested object
    echoing the request URL for one ticker and a string for another, so
    ``pl.DataFrame`` raises ``ComputeError`` whose message embeds ``?token=...``.
    The fetcher must surface the error *type* and a fixed message only, and the
    exception handed to the parallel seam must carry neither message nor cause.
    """
    secret = "synthetic-analyst-normalize-token-unique"
    echoed_url = f"{analyst_source.FINNHUB_BASE_URL}/stock/price-target?symbol=AAPL&token={secret}"

    def _vendor(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/stock/recommendation"):
            return httpx.Response(
                200,
                request=request,
                json=[{"period": "2024-01", "strongBuy": 2, "buy": 1, "hold": 1, "sell": 0, "strongSell": 0}],
            )
        if request.url.params["symbol"] == "AAPL":
            # Vendor drift: a nested object that echoes the credentialed request URL.
            return httpx.Response(200, request=request, json={"targetMean": {"request_url": echoed_url}, "numberOfAnalysts": 4})
        return httpx.Response(200, request=request, json={"targetMean": "123.45", "numberOfAnalysts": 4})

    requests = vendor_transport(_vendor)

    fetcher = AnalystRatingFetcher(api_key=secret, tickers=["AAPL", "MSFT"], retry_attempts=1, retry_delay=0)
    with pytest.raises(RuntimeError) as caught:
        fetcher.fetch(date(2024, 1, 2))

    # The credential really did reach the vendor, and the vendor echoed it back into
    # the exception normalization had to sanitise.
    assert len(requests) == 4 and all(request.url.params["token"] == secret for request in requests)
    assert str(caught.value) == "Analyst ratings normalization failed"
    assert caught.value.__cause__ is None
    assert caught.value.__suppress_context__
    assert secret not in repr(caught.value)
    assert secret not in "".join(traceback.format_exception(caught.value))

    output = rendered_operator_output()
    # Positive control: the operator still got the safe diagnostic...
    assert "ComputeError" in output
    # ...and no message, URL, or token followed it.
    assert secret not in output
    assert analyst_source.FINNHUB_BASE_URL not in output

    def _fetch_pair(ticker: str, trading_date: date) -> Any:
        pair = AnalystRatingFetcher(api_key=secret, tickers=["AAPL", "MSFT"], retry_attempts=1, retry_delay=0)
        return pair.fetch(trading_date).to_dicts()

    result = fetch_items_parallel(["AAPL", "MSFT"], _fetch_pair, date(2024, 1, 2), max_workers=2)

    assert result == []
    output = rendered_operator_output()
    # The parallel seam must re-render the sanitized message, not the raw exception.
    assert "Analyst ratings normalization failed" in output
    assert secret not in output
    assert analyst_source.FINNHUB_BASE_URL not in output


@pytest.mark.parametrize(
    ("failure_kind", "expected_status_code"),
    [("connect", None), ("read_timeout", None), ("503", 503), ("408", 408), ("429", 429)],
)
def test_analyst_transient_request_failures_retry_and_decode_success(
    failure_kind: str,
    expected_status_code: int | None,
    unthrottled_sources: None,
    vendor_transport: Callable[[Callable[[httpx.Request], httpx.Response]], list[httpx.Request]],
    rendered_operator_output: Callable[[], str],
) -> None:
    """Two failed attempts per ticker must be retried, and logged only as mechanics.

    The vendor message carries ``?token=...`` on purpose. tenacity's retry line comes
    from ``core.retry._log_safe_retry`` through the logger bound at import time, so a
    patched ``sources.base.logger`` never sees it — only the rendered stream does.
    """
    secret = "synthetic-analyst-retry-token-unique"
    counts = {ticker: {"recommendation": 0, "price-target": 0} for ticker in ("AAPL", "MSFT")}
    state_lock = Lock()

    def _respond(request: httpx.Request) -> httpx.Response:
        ticker = request.url.params["symbol"]
        endpoint = request.url.path.rsplit("/", maxsplit=1)[-1]
        with state_lock:
            counts[ticker][endpoint] += 1
            attempt = counts[ticker][endpoint]

        if endpoint == "recommendation" and attempt <= 2:
            unsafe_message = f"synthetic provider failure token={secret} at {request.url}"
            if failure_kind == "connect":
                raise httpx.ConnectError(unsafe_message, request=request)
            if failure_kind == "read_timeout":
                raise httpx.ReadTimeout(unsafe_message, request=request)
            return httpx.Response(int(failure_kind), request=request)

        if endpoint == "recommendation":
            return httpx.Response(
                200,
                request=request,
                json=[{"period": "2024-01", "strongBuy": 2, "buy": 1, "hold": 1, "sell": 0, "strongSell": 0}],
            )
        return httpx.Response(200, request=request, json={"targetMean": 123.45, "targetMedian": 120.0, "numberOfAnalysts": 4})

    requests = vendor_transport(_respond)

    def fetch_for_ticker(ticker: str, trading_date: date) -> Any:
        fetcher = AnalystRatingFetcher(api_key=secret, tickers=[ticker], retry_attempts=3, retry_delay=0)
        return fetcher.fetch(trading_date).to_dicts()

    result = fetch_items_parallel(["AAPL", "MSFT"], fetch_for_ticker, date(2024, 1, 2), max_workers=2)

    assert len(result) == 2
    assert {row["ticker"] for row in result} == {"AAPL", "MSFT"}
    assert all(row["consensus_label"] == "strong_buy" and row["consensus_score"] == 1.25 for row in result)
    assert all(row["price_target_mean"] == 123.45 for row in result)
    assert all(values == {"recommendation": 3, "price-target": 1} for values in counts.values())
    assert len(requests) == 8
    assert all(secret in str(request.url) and "/stock/" in str(request.url) for request in requests)

    output = rendered_operator_output()
    # Positive control: exactly four retry events rendered (two per ticker), and the
    # attempt numbers prove the retry actually advanced instead of one line repeating.
    assert output.count(_RETRY_EVENT) == 4
    assert sorted(_RETRY_ATTEMPT.findall(output)) == ["1", "1", "2", "2"]
    if expected_status_code is None:
        assert '"status_code": null' in output
    else:
        assert f'"status_code": {expected_status_code}' in output
    # Positive control: both fetches did eventually succeed and no error was logged.
    assert output.count("Fetched analyst ratings") == 2
    assert "analyst_rating_request_failed" not in output
    assert "fetch_item_failed" not in output
    # The retry line is the leak class: no credential, URL, or vendor text in it.
    assert secret not in output
    assert analyst_source.FINNHUB_BASE_URL not in output
    assert "synthetic provider failure" not in output
    assert "token=" not in output


@pytest.mark.parametrize(("failure_kind", "expected_requests_per_ticker"), [("401", 1), ("shape", 2)])
def test_analyst_nontransient_failures_are_not_retried(
    failure_kind: str,
    expected_requests_per_ticker: int,
    unthrottled_sources: None,
    vendor_transport: Callable[[Callable[[httpx.Request], httpx.Response]], list[httpx.Request]],
    rendered_operator_output: Callable[[], str],
) -> None:
    """A 401 and a malformed body are terminal: one attempt, no retry line, safe fields only.

    The request counter is the evidence for "not retried"; the rendered warning/error
    count is the positive control that something *was* reported for each ticker.
    """
    secret = "synthetic-analyst-no-retry-token-unique"
    counts = {ticker: {"recommendation": 0, "price-target": 0} for ticker in ("AAPL", "MSFT")}
    state_lock = Lock()

    def _respond(request: httpx.Request) -> httpx.Response:
        ticker = request.url.params["symbol"]
        endpoint = request.url.path.rsplit("/", maxsplit=1)[-1]
        with state_lock:
            counts[ticker][endpoint] += 1
        if endpoint == "recommendation" and failure_kind == "401":
            return httpx.Response(401, request=request)
        if endpoint == "recommendation" and failure_kind == "shape":
            return httpx.Response(200, request=request, json={"unexpected": "shape"})
        return httpx.Response(200, request=request, json={"targetMean": 123.45})

    requests = vendor_transport(_respond)

    def fetch_for_ticker(ticker: str, trading_date: date) -> Any:
        fetcher = AnalystRatingFetcher(api_key=secret, tickers=[ticker], retry_attempts=3, retry_delay=0)
        return fetcher.fetch(trading_date).to_dicts()

    result = fetch_items_parallel(["AAPL", "MSFT"], fetch_for_ticker, date(2024, 1, 2), max_workers=2)

    assert result == []
    assert all(sum(values.values()) == expected_requests_per_ticker for values in counts.values())
    assert all(values["recommendation"] == 1 for values in counts.values())
    assert all(secret in str(request.url) and "/stock/" in str(request.url) for request in requests)
    assert sum("/stock/recommendation" in str(request.url) for request in requests) == 2
    assert sum("/stock/price-target" in str(request.url) for request in requests) == (0 if failure_kind == "401" else 2)

    output = rendered_operator_output()
    # Positive control: the terminal failure was reported once per ticker, safely...
    if failure_kind == "401":
        assert output.count("analyst_rating_request_failed") == 2
        assert '"status_code": 401' in output
        assert '"error_type": "HTTPStatusError"' in output
    else:
        assert output.count("analyst_rating_invalid_recommendation_response") == 2
        assert "analyst_rating_request_failed" not in output
    # ...and no retry line was rendered at all: the retry budget went unused.
    assert _RETRY_EVENT not in output
    assert secret not in output
    assert analyst_source.FINNHUB_BASE_URL not in output
    assert "token=" not in output


@pytest.mark.parametrize(
    ("fetcher_type", "expected_event", "endpoint", "disable_var"),
    [
        (EarningsTranscriptFetcher, "transcript_fetch_failed", transcript_source.FINNHUB_BASE_URL, None),
        (StockTwitsFetcher, "stocktwits_symbol_failed", stocktwits_source.STOCKTWITS_API_URL, "enabled"),
    ],
)
def test_provider_401_renders_no_token_or_access_token(
    fetcher_type: type[Any],
    expected_event: str,
    endpoint: str,
    disable_var: str | None,
    unthrottled_sources: None,
    vendor_transport: Callable[[Callable[[httpx.Request], httpx.Response]], list[httpx.Request]],
    rendered_operator_output: Callable[[], str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rejected credential must not be echoed back in the diagnostic that reports it.

    Both fetchers put the secret in the query string (``token=`` / ``access_token=``),
    and both authenticate through ``raise_for_status``. The rendered error must name the
    event, ticker, type and status — and nothing an operator could replay.
    """
    secret = "synthetic-provider-401-credential-unique"

    requests = vendor_transport(lambda request: httpx.Response(401, request=request))

    monkeypatch.setenv("STOCKTWITS_ACCESS_TOKEN", secret)
    monkeypatch.setenv("STOCKTWITS_ENABLED", "true")

    if disable_var is None:
        fetcher = fetcher_type(api_key=secret, tickers=["AAPL"], retry_attempts=3, retry_delay=0)
    else:
        fetcher = fetcher_type(tickers=["AAPL"], retry_attempts=3, retry_delay=0)
    result = fetcher.fetch(date(2024, 1, 2))

    assert result.is_empty()
    assert len(requests) == 1, "a 401 is terminal: the retry budget must not reach the network twice"
    assert secret in str(requests[0].url)

    output = rendered_operator_output()
    # Positive control: the operator was told about the rejection, in safe fields only.
    assert expected_event in output
    assert '"ticker": "AAPL"' in output
    assert '"error_type": "HTTPStatusError"' in output
    assert '"status_code": 401' in output
    # ...and neither the credential nor the URL that carried it survived.
    assert secret not in output
    assert "token=" not in output
    assert "access_token=" not in output
    assert endpoint not in output
    assert _RETRY_EVENT not in output


def test_analyst_request_exception_string_has_no_raw_message_or_cause(
    unthrottled_sources: None,
    vendor_transport: Callable[[Callable[[httpx.Request], httpx.Response]], list[httpx.Request]],
) -> None:
    """The retryable failure object itself must be inert, not just the log line.

    This is the seam ``fetch`` catches and the parallel worker serialises, so its
    ``str``/``repr``/traceback — the forms that reach an operator through an unexpected
    path — must carry no message, no URL, and no cause to walk back to the credential.
    """
    secret = "synthetic-analyst-exception-token-unique"

    def _refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"unsafe synthetic cause token={secret} at {request.url}", request=request)

    requests = vendor_transport(_refuse)
    fetcher = AnalystRatingFetcher(api_key=secret, tickers=["AAPL"], retry_attempts=1, retry_delay=0)

    with pytest.raises(analyst_source._TransientAnalystRequestError) as caught:
        fetcher._get_json("AAPL", "recommendation")

    assert len(requests) == 1 and requests[0].url.params["token"] == secret
    assert str(caught.value) == "Finnhub analyst ratings request failed"
    assert caught.value.__cause__ is None
    # Production raises ``from None``: the raw exception still sits on ``__context__``
    # (that is what the credential-bearing transport message is), so suppression is
    # load-bearing and is asserted through the forms that actually get rendered.
    assert caught.value.__suppress_context__
    assert secret in "".join(traceback.format_exception(caught.value.__context__))
    rendered = "\n".join((str(caught.value), repr(caught.value), "".join(traceback.format_exception(caught.value))))
    assert secret not in rendered
    assert "unsafe synthetic cause" not in rendered
    assert analyst_source.FINNHUB_BASE_URL not in rendered
    assert "token=" not in rendered
