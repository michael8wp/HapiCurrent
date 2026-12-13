# Exchange response fixtures

Offline shape tests only. `source` is the exact public GET or sandbox GET URL, or the OpenAPI document URL plus `example_path` for an extracted example. `observed_us` is a decimal Unix microsecond string at local collection (example extraction for documentation), not exchange event time. Payloads retain venue-native time units and decimal representations; parse fractional JSON numbers losslessly. The snapshots were collected independently, not as one replay window.

- `public_observation`: public BTC/USD product, depth, trades and one-minute candles. Kraken's `uncommitted_start_s` labels the running interval in native seconds.
- `sandbox_mock`: Coinbase Advanced Trade static example responses, not customer records or matching results.
- `documentation_example`: Kraken Spot OpenAPI response examples converted to JSON. The permissions example retains only the permission list within result. No signed requests.

Never use fixtures as grants, executable actions or market truth. Test discovery requires no network. Refresh only from public routes, documented unauthenticated sandbox reads or published examples; review for sensitive fields before saving.
