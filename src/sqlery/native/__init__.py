"""The Python side of the native worker engine.

A native process (the *parent*) claims, stores and supervises. It starts a Python *host*, which
imports the project and forks the *children* that run jobs. ``PROTOCOL.md`` is the contract
between them. Nothing here runs unless ``WORKER_ENGINE`` is ``native`` (see ``launch``).
"""
