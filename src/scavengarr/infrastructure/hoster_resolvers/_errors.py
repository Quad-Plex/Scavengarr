"""Resolver errors that are not a verdict on the link."""

from __future__ import annotations


class ResolutionUnavailable(Exception):
    """The resolver could not reach a verdict.

    The embed was blocked, no mirror was reachable, or the attempt was cut.
    The link itself is not proven dead, so the registry must retry it rather
    than cache it as dead. Unlike a transport error, this says nothing about
    the network stack and is caught by name.
    """
