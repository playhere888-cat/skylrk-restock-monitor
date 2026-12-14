"""Built-in preset lists ("一鍵加入") for Restock Radar.

The app first tries PRESETS_URL (presets.json in the repo, so lists can be
updated without a new release) and falls back to this copy when offline.
"""

PRESETS_URL = "https://raw.githubusercontent.com/playhere888-cat/skylrk-restock-monitor/main/presets.json"

BUILTIN = {
    "version": 1,
    "presets": [
        {
            "id": "skylrk",
            "name": "SKYLRK（LED 耳機、DOMO、JUICE…）",
            "store": {"id": "skylrk", "domain": "skylrk.com", "currency": "USD"},
            "targets": [
                {"handle": "in-ear-wired-earbuds", "label": "PAPER", "note": "LED IN-EAR WIRED EARBUDS", "variants": [], "quantity": 5},
                {"handle": "in-ear-wired-earbuds-1", "label": "FROG", "note": "LED IN-EAR WIRED EARBUDS", "variants": [], "quantity": 5},
                {"handle": "in-ear-wired-earbuds-2", "label": "PASTEL", "note": "LED IN-EAR WIRED EARBUDS", "variants": [], "quantity": 5},
                {"handle": "in-ear-wired-earbuds-3", "label": "LAKE", "note": "LED IN-EAR WIRED EARBUDS", "variants": [], "quantity": 5},
                {"handle": "hoodie-2", "variants": []},
                {"handle": "boxer-brief-3-pack-3", "variants": []},
                {"handle": "domo", "variants": [], "label": "DOMO (S)"},
                {"handle": "domo-spa", "variants": [], "label": "DOMO (S)"},
                {"handle": "domo-puff", "variants": [], "label": "DOMO (S)"},
                {"handle": "domo-factory", "variants": [], "label": "DOMO (S)"},
                {"handle": "domo-m-powder", "variants": [], "label": "DOMO (M)"},
                {"handle": "domo-m-jet", "variants": [], "label": "DOMO (M)"},
                {"handle": "domo-m-frog", "variants": [], "label": "DOMO (M)"},
                {"handle": "juice-i", "variants": [], "label": "JUICE"},
                {"handle": "juice-i-1", "variants": [], "label": "JUICE"},
                {"handle": "juice-i-2", "variants": [], "label": "JUICE"},
                {"handle": "usb-c-charging-cable", "variants": [], "label": "USB-C"},
                {"handle": "lightning-charging-cable", "variants": [], "label": "Lightning"},
            ],
        }
    ],
}


def load_presets(fetch=None):
    """Remote list when reachable and well-formed, else the built-in copy."""
    if fetch is not None:
        try:
            data = fetch(PRESETS_URL)
            if isinstance(data, dict) and isinstance(data.get("presets"), list) and data["presets"]:
                return data["presets"]
        except Exception:  # noqa: BLE001 - offline is fine
            pass
    return BUILTIN["presets"]


def apply_preset(core, config, preset):
    """Merge a preset into config (adds the store if needed). Returns #targets added."""
    st, _ = core.add_store(config, preset["store"]["domain"], preset["store"].get("currency", ""),
                           store_id=preset["store"].get("id"))
    if preset["store"].get("currency") and not st.get("currency"):
        st["currency"] = preset["store"]["currency"]
    have = {t["handle"] for t in st["targets"]}
    added = 0
    for t in preset.get("targets", []):
        if t.get("handle") and t["handle"] not in have:
            st["targets"].append(dict(t))
            have.add(t["handle"])
            added += 1
    return added
