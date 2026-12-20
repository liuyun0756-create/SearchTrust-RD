from pathlib import Path

from app.preflight_v22.extractors import extract_site_signals


FIXTURES = Path(__file__).parent / "fixtures" / "v22_preflight"


def test_extract_site_signals_prioritizes_structured_business_facts() -> None:
    signals = extract_site_signals((FIXTURES / "homepage_complete.html").read_text())

    assert signals.names[0].value == "Acme Plumbing"
    assert signals.names[0].source == "json_ld"
    assert signals.names[0].confidence == "high"
    assert signals.phones[0].value == "+1-512-555-0100"
    assert signals.services[0].value == "Residential Plumbing"
    assert signals.markets[0].country_code == "US"
    assert signals.markets[0].city == "Austin"
    assert signals.markets[0].region == "TX"
    assert signals.operating_models[0].value == "hybrid"
    assert signals.gbp_url and signals.gbp_url.startswith("https://www.google.com/maps/")


def test_extract_site_signals_does_not_invent_market_or_operating_model() -> None:
    signals = extract_site_signals((FIXTURES / "homepage_ambiguous.html").read_text())

    assert signals.markets == ()
    assert signals.operating_models == ()
    assert all(signal.confidence != "high" for signal in signals.names)


def test_extract_site_signals_deduplicates_same_name_from_multiple_sources() -> None:
    signals = extract_site_signals((FIXTURES / "homepage_complete.html").read_text())

    assert [signal.value for signal in signals.names].count("Acme Plumbing") == 1


def test_extract_site_signals_ignores_contract_oversized_structured_fields() -> None:
    document = f'''<script type="application/ld+json">{{
      "@type": "LocalBusiness",
      "name": "{'x' * 241}",
      "address": {{
        "addressLocality": "{'y' * 121}",
        "addressCountry": "US"
      }}
    }}</script>'''

    signals = extract_site_signals(document)

    assert signals.names == ()
    assert signals.markets == ()


def test_extract_site_signals_retains_visible_identity_without_structured_data() -> None:
    document = '''
      <meta property="og:site_name" content="Acme Plumbing">
      <a href="tel:+15125550100">Call +1 (512) 555-0100</a>
    '''

    signals = extract_site_signals(document)

    assert signals.names[0].value == "Acme Plumbing"
    assert signals.names[0].confidence == "medium"
    assert signals.phones[0].source == "visible_phone"


def test_maps_uses_complete_attributes_only_and_decodes_entities_once():
    url = "https://www.google.com/maps/place/Rod&#39;s/data=!1s0x1:0x2?hl=en&amp;entry=ttu"
    ignored = (
        f'<!-- <a href="{url}"> -->'
        f'<script>const link = "{url}"</script><p data-url="{url}">{url}</p>'
        '<a href="https://google.com.example.org/maps/place/Other/data=!1s0x3:0x4"></a>'
    )
    assert extract_site_signals(ignored).gbp_url is None
    for attr in (f'<iframe src="{url}"></iframe>', f"<a href='{url}'>Read reviews</a>"):
        assert extract_site_signals(ignored + attr).gbp_url == (
            "https://www.google.com/maps/place/Rod's/data=!1s0x1:0x2?hl=en&entry=ttu"
        )


def test_existing_google_cid_links_stay_intact():
    # Allbritten, All Star and Lee's frozen branch keys.
    for cid in ("14712879357149848435", "3959786852779329755", "8338722687629414135"):
        url = f"https://www.google.com/maps?cid={cid}"
        assert extract_site_signals(f'<a href="{url}">Map</a>').gbp_url == url


def test_json_ld_same_as_and_has_map_preserve_links_missing_from_attributes():
    from app.preflight_v22.extractors import _MapsLinks

    direct = "https://google.com/maps/place/Art+Douglas/data=!1s0x8094594e38bf8813:0xb9257ef324154063"
    attr = direct.replace("google.com", "www.google.com")
    short = "https://maps.app.goo.gl/ntd1bouKVgoj6rGc8"
    document = f"""
    <script type="application/ld+json">
      {{"@context": {{"@vocab": "http://schema.org/"}}, "@type": "Plumber",
        "sameAs": ["https://example.org/", "{direct}"]}}
    </script>
    <a href="{attr}">Map</a>
    <script type="application/ld+json">
      {{"@type":"LocalBusiness","hasMap":"{short}"}}
    </script>"""
    parser = _MapsLinks()
    parser.feed(document)
    parser.close()
    assert list(parser.links) == [direct, attr, short]
    assert extract_site_signals(document).gbp_url == direct
    assert extract_site_signals(f"""<script type="application/ld+json">
        {{"hasMap":"{short}"}}</script>""").gbp_url == short


def test_json_ld_only_trusts_structured_map_fields_and_valid_google_hosts():
    document = """
    <script>let source = {"hasMap":"https://google.com/maps?cid=1"};</script>
    <script type="application/ld+json">not JSON https://google.com/maps?cid=2</script>
    <script type="application/ld+json">{"description":"https://google.com/maps?cid=3",
      "sameAs":"https://google.com.example.org/maps?cid=4"}</script>"""
    assert extract_site_signals(document).gbp_url is None
    document += """
    <script type="application/ld+json">[{"@graph":[{"hasMap":{"@id":
      "https://google.com/maps/place/Rod&#39;s/data=!1s0x1:0x2?hl=en&amp;entry=ttu"}}]}]</script>"""
    assert extract_site_signals(document).gbp_url == (
        "https://google.com/maps/place/Rod's/data=!1s0x1:0x2?hl=en&entry=ttu"
    )
