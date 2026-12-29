# -*- coding: utf-8 -*-
"""
Created on Sun Mar 29 00:33:45 2026

@author: shane
Test the configuration parsing logic.
"""

# pylint: disable=missing-function-docstring

import re

import pytest

from matrix_premid.__main__ import ProviderConfig


def test_load_custom_providers():
    pc = ProviderConfig()
    custom_cfg = {
        "Custom": {
            "regex": "custom_app",
            "priority": 150,
            "is_video": False,
            "enabled": True,
            "template": "Hello {title}",
        },
        "YouTube Music": {"enabled": False},
    }
    pc.load(custom_cfg)

    # Custom exists
    assert "Custom" in pc.providers
    custom_prov = pc.providers["Custom"]
    assert custom_prov.priority == 150
    assert custom_prov.pattern is not None
    assert custom_prov.template == "Hello {title}"

    # YouTube Music was overridden
    assert pc.providers["YouTube Music"].enabled is False


@pytest.mark.parametrize(
    "providers, message",
    [
        ({"Custom": {"regex": "[unclosed"}}, "provider 'Custom': invalid regex"),
        ({"Custom": {"regex": "a{99999999999}"}}, "provider 'Custom': invalid regex"),
        ({"Custom": {"regex": 5}}, "provider 'Custom': regex must be text"),
        ({"Plex": {"priority": "high"}}, "provider 'Plex': priority must be a number"),
        ({"Plex": {"priority": None}}, "provider 'Plex': priority must be a number"),
        ({"Plex": {"priority": True}}, "provider 'Plex': priority must be a number"),
        ({"Plex": {"priority": 10**400}}, "provider 'Plex': priority must be a number"),
        ({"Plex": {"template": 5}}, "provider 'Plex': template must be text"),
        ({"Plex": {"enabled": "false"}}, "enabled must be true or false"),
        ({"Plex": {"is_video": "no"}}, "is_video must be true or false"),
        ({"Plex": "off"}, "provider 'Plex' must be an object"),
        (["Plex"], "providers must be an object"),
    ],
)
def test_load_rejects_invalid_settings(providers, message):
    """Invalid settings are named, and the previous providers stay in use."""
    pc = ProviderConfig()
    pc.load({"Netflix": {"enabled": False}})
    previous = pc.providers

    with pytest.raises(ValueError, match=re.escape(message)):
        pc.load(providers)

    assert pc.providers is previous


def test_load_accepts_unusual_settings():
    """These worked before validation was added."""
    pc = ProviderConfig()
    pc.load({"Plex": {"priority": -2.5, "note": 5}, "Custom": {"template": ""}})
    assert pc.providers["Plex"].priority == -2.5
    assert pc.providers["Custom"].pattern is None


def test_match_provider_highest_priority():
    pc = ProviderConfig()
    custom_cfg = {
        "Low Priority": {"regex": "shared", "priority": 10, "enabled": True},
        "High Priority": {"regex": "shared", "priority": 100, "enabled": True},
        "Disabled High Priority": {
            "regex": "shared",
            "priority": 200,
            "enabled": False,
        },
    }
    pc.load(custom_cfg)

    match = pc.match_provider("testing shared player")
    assert match is not None
    assert match.name == "High Priority"


def test_match_provider_no_match():
    pc = ProviderConfig()
    pc.load({})
    match = pc.match_provider("something completely random")
    assert match is None


def test_match_provider_empty_string():
    pc = ProviderConfig()
    pc.load({})
    match = pc.match_provider("")
    assert match is None
