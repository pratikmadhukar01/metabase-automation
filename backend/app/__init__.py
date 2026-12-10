"""The Dashboard Assistant backend. Each layer only calls the ones below it:
main (web) -> services -> ai (Gemini) -> changes (feature rules, Metabase writes) -> integrations / safety / db."""
