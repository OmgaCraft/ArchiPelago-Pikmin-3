"""
Journal de session du client Pikmin 3 : tout ce qu'il faut pour améliorer l'APWorld après une partie test.

Dossier (un sous-dossier par session) : <dossier utilisateur d'Archipelago>/logs/Pikmin3_Test/session_AAAA-MM-JJ_HHMMSS/
  - info.json            : version, options du slot (écrit au début, mis à jour à l'autosauvegarde) ;
  - events.jsonl         : une ligne JSON par événement (jour, items reçus, checks, zones, notes, erreurs…) ;
  - memory_diff.jsonl    : octets de l'objet d'état qui changent (décalage, ancienne et nouvelle valeur) — sert à trouver
                           les bits des fruits, des notes, des zones… ;
  - autosave.json        : résumé de la partie, réécrit toutes les AUTOSAVE_SECONDS (écriture atomique) ;
  - state_dayN.bin / state_latest.bin : copies de l'objet d'état (données personnelles : ne jamais publier).

Rien n'est envoyé nulle part. Tout est écrit ligne par ligne et vidé tout de suite : un plantage ne perd rien.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime
from typing import Any, Optional

import Utils

from ..data import memory_map as mm

AUTOSAVE_SECONDS = 60.0
DIFF_INTERVAL_SECONDS = 1.0
STATE_DUMP_SIZE = 0x2B00          # couvre tous les champs connus (le plus haut : +0x28A7)
MAX_DIFF_BYTES = 400              # au-delà : chargement d'une journée, on note un seul « changement massif »
VOLATILE_OFFSETS = range(0x50, 0x54)  # jus (f32) : déjà suivi à part


class SessionLog:
    def __init__(self, slot_name: str, directory: Optional[str] = None) -> None:
        stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
        base = directory or Utils.user_path("logs", "Pikmin3_Test")
        self.directory = os.path.join(base, f"session_{stamp}")
        os.makedirs(self.directory, exist_ok=True)
        self.slot_name = slot_name
        self.started = time.time()
        self.last_autosave = 0.0
        self.last_diff = 0.0
        self.previous_state: Optional[bytes] = None
        self.previous_summary: dict[str, Any] = {}
        self.counters: dict[str, int] = {"events": 0, "diff_bytes": 0, "items": 0, "checks": 0, "errors": 0}
        self.last_day_dumped: Optional[int] = None

    # --- Écriture -----------------------------------------------------------------

    def _append(self, name: str, record: dict[str, Any]) -> None:
        record = {"t": datetime.now().strftime("%H:%M:%S.%f")[:-3], **record}
        with open(os.path.join(self.directory, name), "a", encoding="utf-8") as file:
            file.write(json.dumps(record, ensure_ascii=False) + "\n")

    def _write_atomic(self, name: str, data: bytes) -> None:
        path = os.path.join(self.directory, name)
        with open(path + ".tmp", "wb") as file:
            file.write(data)
        os.replace(path + ".tmp", path)

    def event(self, kind: str, **data: Any) -> None:
        self.counters["events"] += 1
        if kind == "error":
            self.counters["errors"] += 1
        self._append("events.jsonl", {"kind": kind, **data})

    def write_info(self, world_version: str, slot_data: dict[str, Any]) -> None:
        info = {"slot": self.slot_name, "world_version": world_version,
                "started": datetime.fromtimestamp(self.started).isoformat(timespec="seconds"),
                "slot_data": slot_data}
        self._write_atomic("info.json", json.dumps(info, ensure_ascii=False, indent=1, default=str).encode("utf-8"))

    # --- Observation de la partie -------------------------------------------------

    def summarize(self, snap: Any, ctx: Any) -> dict[str, Any]:
        """Valeurs qui comptent pour suivre la partie (comparées d'un passage à l'autre)."""
        from . import game_interface as gi  # import tardif : évite un cycle
        notes = {chr(ord("A") + c): sum(bin(b).count("1") for b in data) for c, data in enumerate(snap.note_categories)}
        return {
            "day": snap.day,
            "juice": round(snap.juice, 2),
            "fruits_juiced": snap.fruits_juiced,
            "fruit_types": snap.fruit_type_count,
            "key_items": f"0x{snap.key_item_bits:02X}",
            "onions_discovered": f"0x{snap.onion_bits:02X}",
            "onions_merged": f"0x{snap.onion_merged:02X}",
            "zones": f"0x{snap.open_areas:02X}",
            "population": snap.population,
            "field": snap.field,
            "notes": notes,
            "boss_defeated": gi.final_boss_defeated(ctx.memory, snap),
            "story_progress": ctx.memory.read_u8(snap.state_address + mm.STATE_STORY_PROGRESS),
            "limit": ctx.pikmin_limit(),
            "items_applied": ctx.applied_index,
            "items_received": len(ctx.items_received),
        }

    def observe(self, ctx: Any, snap: Any) -> None:
        """Appelé à chaque passage de la boucle : événements de haut niveau, différences d'octets, autosauvegarde."""
        now = time.time()
        summary = self.summarize(snap, ctx)
        for key, value in summary.items():
            old = self.previous_summary.get(key)
            if old != value and key not in ("items_applied", "items_received"):
                if key == "juice" and old is not None and abs(value - old) < 0.01:
                    continue
                self.event("change", field=key, old=old, new=value)
        self.previous_summary = summary

        if now - self.last_diff >= DIFF_INTERVAL_SECONDS:
            self.last_diff = now
            self._diff_state(ctx, snap)
        if self.last_day_dumped != snap.day:
            self.last_day_dumped = snap.day
            self._dump_state(ctx, snap, f"state_day{snap.day}.bin")
        if now - self.last_autosave >= AUTOSAVE_SECONDS:
            self.autosave(ctx, snap, summary)

    def _diff_state(self, ctx: Any, snap: Any) -> None:
        try:
            current = ctx.memory.read(snap.state_address, STATE_DUMP_SIZE)
        except Exception:  # lecture ratée : on réessaie au prochain passage
            return
        previous = self.previous_state
        self.previous_state = current
        if previous is None:
            return
        changes = [(i, previous[i], current[i]) for i in range(STATE_DUMP_SIZE)
                   if previous[i] != current[i] and i not in VOLATILE_OFFSETS]
        if not changes:
            return
        if len(changes) > MAX_DIFF_BYTES:
            self._append("memory_diff.jsonl", {"bulk": len(changes), "day": snap.day})
            return
        self.counters["diff_bytes"] += len(changes)
        self._append("memory_diff.jsonl", {
            "day": snap.day,
            "changes": [[f"0x{i:04X}", f"0x{old:02X}", f"0x{new:02X}"] for i, old, new in changes],
        })

    def _dump_state(self, ctx: Any, snap: Any, name: str) -> None:
        try:
            self._write_atomic(name, ctx.memory.read(snap.state_address, STATE_DUMP_SIZE))
        except Exception:
            pass

    def autosave(self, ctx: Any, snap: Any, summary: Optional[dict[str, Any]] = None) -> None:
        self.last_autosave = time.time()
        data = {
            "saved_at": datetime.now().isoformat(timespec="seconds"),
            "session_minutes": round((time.time() - self.started) / 60, 1),
            "counters": self.counters,
            "summary": summary or self.summarize(snap, ctx),
            "received_items": [{"name": getattr(item, "item", None), "from": getattr(item, "player", None)}
                               for item in ctx.items_received][-200:],
            "locations_checked": sorted(ctx.locations_checked),
        }
        self._write_atomic("autosave.json", json.dumps(data, ensure_ascii=False, indent=1, default=str).encode("utf-8"))
        self._dump_state(ctx, snap, "state_latest.bin")

    def close(self, ctx: Any) -> None:
        self.event("session_end", minutes=round((time.time() - self.started) / 60, 1))
        snap = ctx.last_snapshot
        if snap is not None and ctx.memory is not None:
            try:
                self.autosave(ctx, snap)
            except Exception:
                pass
