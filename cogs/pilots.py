import logging
import re
import urllib.parse
from datetime import datetime, timedelta

import aiohttp
import discord
from bs4 import BeautifulSoup
from discord.ext import commands

import os

logger = logging.getLogger(__name__)

SITE_URL = os.getenv("RACES_SITE_URL", "https://paramourduspin.fun")

TIER_ICONS = {
    "platinum": "💎",
    "gold":     "🥇",
    "silver":   "🥈",
    "bronze":   "🥉",
}


def _tier_icon(tier: str) -> str:
    for key, icon in TIER_ICONS.items():
        if key in tier.lower():
            return icon
    return "🏅"


# Les emojis de podium remplacent le numéro de rang pour les positions 1, 2, 3
PODIUM_RANKS = {
    "🥇": "#1",
    "🥈": "#2",
    "🥉": "#3",
}


def _clean_tier(tier: str) -> str:
    """Retire le préfixe 'Ladder' et normalise la casse (ex: 'LadderBronze' → 'Bronze')."""
    return re.sub(r"(?i)ladder", "", tier).strip()


def _abbreviate_name(name: str) -> str:
    """Abrège le prénom : 'Romain Roussel' → 'R Roussel'."""
    parts = name.split()
    if len(parts) >= 2:
        return f"{parts[0][0]} {' '.join(parts[1:])}"
    return name


def _parse_rank(text: str) -> str:
    """Convertit un texte de rang en '#N' : emoji podium ou '#12' textuel."""
    if text in PODIUM_RANKS:
        return PODIUM_RANKS[text]
    m = re.search(r"#(\d+)", text)
    if m:
        return f"#{m.group(1)}"
    return ""


def _normalize_stat(value: str) -> str:
    """Normalise les valeurs de stats HTML :
    - Espace entre chiffre et lettre : '14 475Crédits' → '14 475 Crédits'
    - Supprime l'espace après '/' : '53/ 200' → '53/200'
    """
    value = re.sub(r"(\d)([A-Za-zÀ-ÿ])", r"\1 \2", value)
    value = re.sub(r"/\s+", "/", value)
    return value


class Pilots(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self._cache: list[str] = []
        self._cache_at: datetime | None = None

    # ── Cache pilotes ─────────────────────────────────────────────

    async def _fetch_pilots(self) -> list[str]:
        """Retourne la liste des noms de pilotes (cache 1 h)."""
        now = datetime.utcnow()
        if self._cache_at and (now - self._cache_at) < timedelta(minutes=5):
            return self._cache

        try:
            async with aiohttp.ClientSession() as s:
                async with s.get(
                    f"{SITE_URL}/pilotes", timeout=aiohttp.ClientTimeout(total=10)
                ) as r:
                    html = await r.text()

            soup = BeautifulSoup(html, "html.parser")
            seen, pilots = set(), []
            for a in soup.find_all("a", href=True):
                href = a["href"]
                if href.startswith("/pilotes/") and href != "/pilotes":
                    name = urllib.parse.unquote(href[len("/pilotes/"):])
                    if name and name not in seen:
                        seen.add(name)
                        pilots.append(name)

            self._cache = pilots
            self._cache_at = now
            logger.info("Cache pilotes mis à jour : %d pilotes", len(pilots))
        except Exception as e:
            logger.error("Erreur récupération liste pilotes : %s", e)

        return self._cache

    # ── Parsing fiche pilote ──────────────────────────────────────

    def _parse_profile(self, html: str, username: str, url: str) -> discord.Embed | None:
        soup = BeautifulSoup(html, "html.parser")

        # Nom affiché
        h1 = soup.find("h1", class_=lambda c: c and "text-3xl" in c)
        if not h1:
            return None
        display_name = h1.get_text(strip=True)

        # Rang global
        rank = ""
        for span in soup.find_all("span"):
            t = span.get_text(strip=True)
            if "au classement global" in t:
                rank = t
                break

        # Badge classe principale + rang (juste sous le nom)
        main_class = ""
        main_rank = ""
        if h1:
            parent = h1.parent
            for _ in range(4):
                if parent is None:
                    break
                badge = parent.find(
                    "span", class_=lambda c: c and "font-mono" in c and "text-xs" in c
                )
                if badge:
                    main_class = badge.get_text(strip=True)
                    # Chercher le rang dans les siblings : emoji podium (🥇=#1) ou #N textuel
                    for sib in badge.find_next_siblings("span"):
                        text = sib.get_text(strip=True)
                        r = _parse_rank(text)
                        if r:
                            main_rank = r
                            break
                    break
                parent = parent.parent

        # Boîtes de stats (argent / réputation / courses)
        stats: dict[str, str] = {}
        for box in soup.find_all(
            "div",
            class_=lambda c: c and "rounded-xl" in c and "p-3" in c and "border" in c,
        ):
            label_el = box.find("p", class_=lambda c: c and "uppercase" in c)
            value_el = box.find("p", class_=lambda c: c and "text-xl" in c)
            if label_el and value_el:
                stats[label_el.get_text(strip=True)] = _normalize_stat(value_el.get_text(strip=True))

        # Progression par classe
        classes = []
        for card in soup.find_all(
            "div",
            class_=lambda c: c and "rounded-xl" in c and "p-4" in c and "border" in c,
        ):
            class_el = card.find("span", class_=lambda c: c and "font-mono" in c)
            if not class_el:
                continue

            class_name = class_el.get_text(strip=True)

            # Rang dans cette classe : emoji podium (🥇=#1, 🥈=#2, 🥉=#3) ou #N textuel
            # Le span concerné a la classe "text-brand-muted" juste après le nom de classe
            class_rank = ""
            for span in card.find_all("span", class_=lambda c: c and "text-brand-muted" in c):
                text = span.get_text(strip=True)
                r = _parse_rank(text)
                if r:
                    class_rank = r
                    break

            # Tier (Bronze / Silver…)
            tier = ""
            for span in card.find_all("span"):
                t = span.get_text(strip=True)
                if any(x in t.lower() for x in ["bronze", "silver", "gold", "platinum"]):
                    tier = _clean_tier(t)
                    break

            # XP valeur
            xp_el = card.find("p", class_=lambda c: c and "text-xl" in c)
            xp = xp_el.get_text(strip=True) if xp_el else "—"

            # Texte de progression XP (ex: "898 XP → SILVER")
            xp_next = ""
            for p in card.find_all("p", class_=lambda c: c and "text-xs" in c):
                t = p.get_text(strip=True)
                if "→" in t:
                    xp_next = t
                    break

            # Points Ladder
            ladder_pts = ""
            ladder_next = ""
            sections = card.find_all(
                "div", class_=lambda c: c and "mb-3" in c
            )
            for sec in sections:
                label_el = sec.find(
                    "span", class_=lambda c: c and "uppercase" in c
                )
                if label_el and "LADDER" in label_el.get_text():
                    pts_el = sec.find(
                        "span", class_=lambda c: c and "text-xl" in c
                    )
                    if pts_el:
                        ladder_pts = pts_el.get_text(strip=True) + " pts"
                    for p in sec.find_all("p", class_=lambda c: c and "text-xs" in c):
                        t = p.get_text(strip=True)
                        if "→" in t:
                            ladder_next = t
                            break

            classes.append(
                {
                    "class": class_name,
                    "rank": class_rank,
                    "tier": tier,
                    "xp": xp,
                    "xp_next": xp_next,
                    "ladder_pts": ladder_pts,
                    "ladder_next": ladder_next,
                }
            )

        # ── Construction embed ──────────────────────────────────────
        embed = discord.Embed(
            title=f"🏎️  {display_name}",
            url=url,
            color=0xE63946,
        )
        desc_parts = []
        if main_class or main_rank:
            badge = f"**{main_class}**" if main_class else ""
            if main_rank:
                badge += f"  `{main_rank}`"
            if badge:
                desc_parts.append(f"🏎️ {badge.strip()}")
        if rank:
            desc_parts.append(f"🏆 **{rank}**")
        if desc_parts:
            embed.description = "\n".join(desc_parts)

        if stats.get("ARGENT"):
            embed.add_field(name="💰 Argent", value=stats["ARGENT"], inline=True)
        if stats.get("RÉPUTATION"):
            embed.add_field(name="⭐ Réputation", value=stats["RÉPUTATION"], inline=True)
        if stats.get("COURSES TERMINÉES"):
            embed.add_field(name="🏁 Courses", value=stats["COURSES TERMINÉES"], inline=True)

        if classes:
            embed.add_field(
                name="📊 Progression par classe",
                value="​",
                inline=False,
            )
            for c in classes:
                icon = _tier_icon(c["tier"])
                lines = []
                if c["rank"]:
                    lines.append(f"**Classement :** `{c['rank']}`")
                if c["xp"]:
                    lines.append(f"**XP :** {c['xp']}")
                if c["xp_next"]:
                    lines.append(f"↗️ {c['xp_next']}")
                if c["ladder_pts"]:
                    lines.append(f"**Ladder :** {c['ladder_pts']}")
                if c["ladder_next"]:
                    lines.append(f"↗️ {c['ladder_next']}")
                embed.add_field(
                    name=f"{c['class']}  ·  Classement {c['tier']}",
                    value="\n".join(lines) or "—",
                    inline=True,
                )

        embed.set_footer(text="Par amour du spin · paramourduspin.fun")
        return embed

    # ── Commande ──────────────────────────────────────────────────

    @discord.app_commands.command(
        name="fichepilote",
        description="Affiche la fiche d'un pilote du serveur",
    )
    @discord.app_commands.describe(pilote="Nom du pilote (tapez pour rechercher)")
    async def fiche_pilote(self, interaction: discord.Interaction, pilote: str):
        await interaction.response.defer()

        url = f"{SITE_URL}/pilotes/{urllib.parse.quote(pilote)}"
        try:
            async with aiohttp.ClientSession() as s:
                async with s.get(url, timeout=aiohttp.ClientTimeout(total=10)) as r:
                    if r.status == 404:
                        await interaction.followup.send(
                            f"❌ Pilote **{pilote}** introuvable sur le site.",
                            ephemeral=True,
                        )
                        return
                    html = await r.text()
        except Exception as e:
            await interaction.followup.send(
                f"❌ Erreur lors de la récupération : {e}", ephemeral=True
            )
            return

        embed = self._parse_profile(html, pilote, url)
        if embed is None:
            await interaction.followup.send(
                f"❌ Impossible de lire la fiche de **{pilote}**.", ephemeral=True
            )
            return

        await interaction.followup.send(embed=embed)

    @fiche_pilote.autocomplete("pilote")
    async def pilot_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[discord.app_commands.Choice]:
        pilots = await self._fetch_pilots()
        # Filtrer sur le nom abrégé ET le nom complet pour que les deux marchent à la recherche
        matches = [
            p for p in pilots
            if current.lower() in p.lower() or current.lower() in _abbreviate_name(p).lower()
        ][:25]
        return [
            discord.app_commands.Choice(name=_abbreviate_name(p), value=p)
            for p in matches
        ]


    def invalidate_cache(self):
        """Invalide le cache pour forcer un rechargement au prochain appel."""
        self._cache = []
        self._cache_at = None

    @discord.app_commands.command(
        name="refresh-pilotes",
        description="[STAFF] Force le rechargement de la liste des pilotes",
    )
    async def refresh_pilots(self, interaction: discord.Interaction):
        if interaction.guild is None:
            await interaction.response.send_message("❌ Commande serveur uniquement.", ephemeral=True)
            return
        staff_role = interaction.guild.get_role(1424791316881211412)
        if staff_role is None or staff_role not in interaction.user.roles:
            await interaction.response.send_message("❌ Réservé au Staff.", ephemeral=True)
            return
        self.invalidate_cache()
        pilots = await self._fetch_pilots()
        await interaction.response.send_message(
            f"✅ Cache rechargé — **{len(pilots)} pilotes** trouvés.", ephemeral=True
        )

async def setup(bot):
    await bot.add_cog(Pilots(bot))
