"""Small corrections to Bumble's classic L2CAP (0.0.236), applied once at start (1.4.1).

Apple devices put options in their Configuration Request that Bumble does not know (Flush
Timeout, QoS): it answers "unknown options" and the channel never opens, without a line in
the log. This is what kept the control channel of the AirPods closed on 2026-12-24 (see
also google/bumble issue 1040). Those options only describe what the peer will do with its
own packets, so accepting them means going on without them; options marked as hints (high
bit of the type) must be ignored by the specification.
"""
from __future__ import annotations

import logging

log = logging.getLogger("sonatina")

FLUSH_TIMEOUT = 0x02
QOS = 0x03
TRACED_PSM = {0x1001}            # channels whose negotiation goes to the log (AirPods)


def accepted_options(raw: bytes) -> bytes:
    """The options left for Bumble to judge."""
    out = bytearray()
    at = 0
    while at + 2 <= len(raw):
        end = at + 2 + raw[at + 1]
        if raw[at] not in (FLUSH_TIMEOUT, QOS) and not raw[at] & 0x80:
            out += raw[at:end]
        at = end
    return bytes(out)


def install() -> None:
    from bumble.l2cap import ClassicChannel

    if getattr(ClassicChannel, "_sonatina", False):
        return
    ClassicChannel._sonatina = True                                    # type: ignore[attr-defined]
    on_request, on_response = ClassicChannel.on_configure_request, ClassicChannel.on_configure_response
    on_connection, on_disconnection = ClassicChannel.on_connection_response, ClassicChannel.on_disconnection_request

    def trace(channel, text: str, *args) -> None:
        if channel.psm in TRACED_PSM:
            log.info("L2CAP %d (%s): " + text, channel.source_cid, channel.state.name, *args)

    def configure_request(self, request) -> None:
        trace(self, "configuration from the headset: %s, flags %d", bytes(request.options).hex(" ") or "-",
              request.flags)
        request.options = accepted_options(bytes(request.options))
        on_request(self, request)

    def configure_response(self, response) -> None:
        trace(self, "answer to ours: result %d, %s", int(response.result), bytes(response.options).hex(" ") or "-")
        on_response(self, response)

    def connection_response(self, response) -> None:
        trace(self, "connection answer: result %d, status %d", int(response.result), int(response.status))
        on_connection(self, response)

    def disconnection_request(self, request) -> None:
        trace(self, "closed by the headset")
        on_disconnection(self, request)

    ClassicChannel.on_configure_request = configure_request            # type: ignore[method-assign]
    ClassicChannel.on_configure_response = configure_response          # type: ignore[method-assign]
    ClassicChannel.on_connection_response = connection_response        # type: ignore[method-assign]
    ClassicChannel.on_disconnection_request = disconnection_request    # type: ignore[method-assign]
