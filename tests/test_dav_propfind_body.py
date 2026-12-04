"""PROPFIND bodies name every property with a declared prefix."""
import xml.etree.ElementTree as ET

from herald import dav


def _body(props):
    captured = {}
    client = dav.Client.__new__(dav.Client)

    def request(method, url, body=None, headers=None):
        captured["body"] = body
        raise dav.DavError("stop", 0)

    client.request = request
    try:
        client.propfind("https://dav.example/principal", props)
    except dav.DavError:
        pass
    return captured["body"]


def _tags(body):
    return [el.tag for el in ET.fromstring(body).iter()]  # undeclared prefixes fail here


def test_carddav_prefix_survives():
    # "card:" ends in "d:"; a substring replace once made it "carD:", and
    # Purelymail answered the address book discovery with 400.
    body = _body(["card:addressbook-home-set"])
    assert "carD:" not in body
    assert "{urn:ietf:params:xml:ns:carddav}addressbook-home-set" in _tags(body)


def test_dav_prefix_is_rewritten_and_others_kept():
    tags = _tags(_body(["d:current-user-principal", "c:calendar-home-set", "cs:getctag"]))
    assert "{DAV:}current-user-principal" in tags
    assert "{urn:ietf:params:xml:ns:caldav}calendar-home-set" in tags
    assert "{http://calendarserver.org/ns/}getctag" in tags
