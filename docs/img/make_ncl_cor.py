"""Картинка CoR и NCL rate по годам для README: python docs/img/make_ncl_cor.py [путь к базе]."""
import sqlite3
import sys
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

db = sys.argv[1] if len(sys.argv) > 1 else "credit_sim.db"
rows = sqlite3.connect(db).execute(
    "SELECT year, cor, ncl_rate FROM ncl_annual WHERE year BETWEEN 2010 AND 2015 ORDER BY year").fetchall()
years = [str(r[0]) for r in rows]
cor = [100 * r[1] for r in rows]
ncl = [100 * r[2] for r in rows]

blue, orange, ink, muted, grid = "#247CE0", "#F27432", "#1A1A1A", "#666666", "#E6E6E6"
fig, ax = plt.subplots(figsize=(13.5, 6.8), dpi=100)
x = range(len(years))
w = 0.34
for xs, vals, color, label in ((-w / 2 - 0.02, cor, blue, "Cost of Risk"), (w / 2 + 0.02, ncl, orange, "NCL rate (списания)")):
    bars = ax.bar([i + xs for i in x], vals, w, color=color, label=label, edgecolor="white", linewidth=2, zorder=3)
    for b, v in zip(bars, vals):
        ax.text(b.get_x() + b.get_width() / 2, v + 0.15, f"{v:.1f}", ha="center", va="bottom", fontsize=12, color=ink)
ax.set_xticks(list(x), years, fontsize=14, color=ink)
ax.tick_params(axis="y", labelsize=14, colors=muted, length=0)
ax.tick_params(axis="x", length=0)
ax.set_ylabel("% от среднего портфеля", fontsize=14, color=muted)
ax.set_ylim(0, max(cor) * 1.12)
ax.grid(axis="y", color=grid, zorder=0)
for side in ("top", "right", "left"):
    ax.spines[side].set_visible(False)
ax.spines["bottom"].set_color("#BBBBBB")
ax.legend(loc="upper left", bbox_to_anchor=(0, 1.12), ncol=2, frameon=False, fontsize=14)
fig.text(0.053, 0.95, "Cost of Risk и NCL rate по годам, %", fontsize=17, color=ink)
fig.text(0.053, 0.03, "2010: формирование резерва на портфеле, растущем с нуля. Списания начинаются через 24 мес. после дефолта.",
         fontsize=12, color=muted)
fig.subplots_adjust(left=0.053, right=0.98, top=0.82, bottom=0.12)
out = Path(__file__).with_name("ncl_cor.png")
fig.savefig(out)
print(out)
