"""An app that answers webhooks to http://hook.parity/ and logs each one as an event.

It replaces the network under ``httpx``, not sqlery's code, in whichever process posts.
"""

import json
import socket

HOST = "hook.parity"


def install() -> None:
    import httpx

    resolve, post = socket.getaddrinfo, httpx.Client.post

    def getaddrinfo(host, port, *args, **kwargs):
        # a public address: sqlery refuses the others
        return resolve("93.184.216.34" if host == HOST else host, port, *args, **kwargs)

    def answer(self, url, *args, **kwargs):
        if not (kwargs.get("headers") or {}).get("Host", "").startswith(HOST):
            return post(self, url, *args, **kwargs)
        from parity_tasks import emit, gate

        body = json.loads(kwargs["content"])
        emit("webhook", job=str(body["job_id"]), about=body["event"], error=body["error"])
        if url.endswith("/gated"):
            gate("webhook")
        return httpx.Response(200)

    socket.getaddrinfo, httpx.Client.post = getaddrinfo, answer
