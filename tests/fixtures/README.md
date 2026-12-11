# Fixtures

Copied from the verified F1 Swift project on 2026-12-09. Provenance and
capture date are preserved exactly. **Do not present a synthetic fixture as
real.**

| File | Provenance | Notes |
|---|---|---|
| `zara_urls.json` | real | 16 product URLs from ES/US/FR/JP sitemaps plus user and legacy URLs. Captured 2026-12-09. |
| `zara_pdp_normal.json` | real | PDP `p08281401`, trimmed from `window.zara.viewPayload` captured with WKWebView. Includes S/M/L `low_on_stock` and XL `out_of_stock`. |
| `zara_pdp_back_soon.json` | real | PDP `p08281402`, trimmed; includes XL `coming_soon`. |
| `zara_pdp_out_of_stock.json` | real | Subset of PDP `p08281401` with size XL `out_of_stock`. |
| `zara_bundle.json` | real | Bundle/look `pT9946345539`; top product `LOOK` and one bundle product with sizes. |
| `zara_blocked.html` | real | Akamai interstitial HTML; `bm-verify` tokens redacted. |
| `zara_decoy_availability.json` | real | Decoy payload from the `availability` endpoint; fixed SKUs. |
| `zara_embedded_pdp.html` | synthetic | HTML wrapper that embeds the real `zara_pdp_normal.json` payload in `window.zara.viewPayload` to test the extractor. |
| `zara_no_sizes.json` | synthetic | Hypothetical color without sizes. Marked `_fixture.provenance=synthetic`. |
| `zara_schema_changed.json` | synthetic | Unknown schema used to force `ZaraSchemaChanged`. Marked `_fixture.provenance=synthetic`. |

The real fixtures are public Zara data. They were trimmed to remove analytics,
tokens and unnecessary fields. Stock and prices may have changed since capture;
they are a snapshot, not live data.

`zara_embedded_pdp.html` is synthetic only as a container: the JSON it embeds
is the real `zara_pdp_normal.json` payload. It is used by tests without any
network access.
