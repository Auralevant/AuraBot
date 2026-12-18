"""
Mystery Blackjack - a discord.py (2.x) cog.

Drop this file in your cogs folder and load it with:
    await bot.load_extension("cogs.mysteryblackjack")   # adjust the path to yours

Commands:
    !mysteryblackjack  (aliases !mysterybj, !mbj)   start your game
"""

import asyncio
import random
import secrets
import time
from functools import lru_cache, partial
from itertools import combinations_with_replacement

import discord
from discord.ext import commands

# --------------------------------------------------------------------------- #
# CONFIG - edit these
# --------------------------------------------------------------------------- #
PLAY_IN_DM = False              # True = game runs in the player's DMs (keeps their intel private)
MAX_TURNS = 30
TIME_LIMIT = 30 * 60            # seconds from the moment !mysteryblackjack is run; auto-ends after this
WARNINGS = (15, 10, 5, 1)       # minutes remaining at which a warning message is sent
MIN_ACES = 1                    # every deal contains at least this many Aces...
MIN_FACES = 2                   # ...and at least this many face cards (J/Q/K)

# Exactly 16 people. Rename freely (names or letters).
PEOPLE = [
    "Alicia", "Blake", "Carrie", "Dean", "Eliza", "Fuego", "Gloria", "Hyunjin",
    "Imani", "Jaxon", "Kira", "Lane", "Missy", "Nathan", "Olivia", "Pedro",
]

# slot number -> required number of people
SLOTS = {1: 2, 2: 2, 3: 3, 4: 3, 5: 4}

# method key -> (display name, emoji, people to select, cooldown in turns)
METHODS = {
    "sum":         ("Sum",         "➕", 3, 2),
    "parity":      ("Odd or Even", "🎲", 1, 3),
    "compare":     ("Compare",     "⚖️", 2, 3),
    "interrogate": ("Interrogate", "🕵️", 1, 2),
    "serum":       ("Truth Serum", "💉", 1, 4),
}

# Compare treats an Ace as 1. (Set True to make Aces a coin flip 1/11 like Sum does.)
ACE_RANDOM_IN_COMPARE = False

# --------------------------------------------------------------------------- #
# CARD LOGIC
# --------------------------------------------------------------------------- #
RANK_LABELS = ["A", "2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K"]
NUM_RANKS = len(RANK_LABELS)


def base_value(rank: int) -> int:
    """Value with Ace = 1. rank is an index into RANK_LABELS."""
    return 1 if rank == 0 else min(rank + 1, 10)


def best_total(ranks) -> int:
    """Best blackjack total for a hand: Aces count 1 or 11, highest total that doesn't bust."""
    base = sum(base_value(r) for r in ranks)
    aces = sum(1 for r in ranks if r == 0)
    best = base
    for k in range(1, aces + 1):
        if base + 10 * k <= 21:
            best = base + 10 * k
    return best


def parity_of(rank: int) -> str:
    if rank >= 10:
        return "Face"
    if rank == 0:
        return "Odd"
    return "Odd" if (rank + 1) % 2 else "Even"


# Every multiset of ranks (as count vectors) of each slot size that makes exactly 21.
HANDS = {}
for _size in set(SLOTS.values()):
    _hands = []
    for _combo in combinations_with_replacement(range(NUM_RANKS), _size):
        if best_total(_combo) == 21:
            _counts = [0] * NUM_RANKS
            for _r in _combo:
                _counts[_r] += 1
            _hands.append(tuple(_counts))
    HANDS[_size] = _hands

SOLVE_ORDER = sorted(SLOTS.values(), reverse=True)  # biggest hands first prunes fastest


@lru_cache(maxsize=None)
def _solvable(step: int, counts: tuple) -> bool:
    if step == len(SOLVE_ORDER):
        return True
    for hand in HANDS[SOLVE_ORDER[step]]:
        if all(c >= h for c, h in zip(counts, hand)):
            if _solvable(step + 1, tuple(c - h for c, h in zip(counts, hand))):
                return True
    return False


def deal(seed):
    """
    Deal for one game. Re-rolled until:
      - there are at least MIN_ACES Aces and MIN_FACES face cards among the people, and
      - all 5 slots can be filled with exactly 21 (using each person once).
    The same seed always gives the same deal.
    """
    rng = random.Random(seed)
    while True:
        ranks = [rng.randrange(NUM_RANKS) for _ in PEOPLE]
        if sum(1 for r in ranks if r == 0) < MIN_ACES:
            continue
        if sum(1 for r in ranks if r >= 10) < MIN_FACES:
            continue
        counts = [0] * NUM_RANKS
        for r in ranks:
            counts[r] += 1
        if _solvable(0, tuple(counts)):
            _solvable.cache_clear()
            return ranks


def fmt_time(seconds) -> str:
    seconds = int(round(seconds))
    return f"{seconds // 60}:{seconds % 60:02d}"


# --------------------------------------------------------------------------- #
# GAME STATE
# --------------------------------------------------------------------------- #
class Game:
    def __init__(self, ranks, seed=None):
        self.ranks = ranks
        self.seed = seed
        self.turn = 0                                   # turns used
        self.cooldowns = {m: 0 for m in METHODS}
        self.log = []                                   # intel log lines
        self.interrogated = set()
        self.submissions = {}                           # slot -> [person indexes]
        self.used_people = set()

    @property
    def turns_left(self):
        return MAX_TURNS - self.turn

    @property
    def over(self):
        return self.turn >= MAX_TURNS or len(self.submissions) == len(SLOTS)

    def spend_turn(self, method=None):
        """Every confirmed action (including Submit) costs one turn and ticks cooldowns down."""
        self.turn += 1
        for m in self.cooldowns:
            self.cooldowns[m] = max(0, self.cooldowns[m] - 1)
        if method in METHODS:
            self.cooldowns[method] = METHODS[method][3]

    def free_slots(self):
        return [s for s in SLOTS if s not in self.submissions]

    def people_left(self):
        return [i for i in range(len(PEOPLE)) if i not in self.used_people]


def names(idxs):
    return ", ".join(f"**{PEOPLE[i]}**" for i in idxs)


# --------------------------------------------------------------------------- #
# UI
# --------------------------------------------------------------------------- #
class GameView(discord.ui.View):
    def __init__(self, cog, game, owner):
        super().__init__(timeout=None)          # the 30-minute limit is enforced by our own timer
        self.cog = cog
        self.game = game
        self.owner = owner
        self.message = None
        self.start_time = time.time()
        self.deadline = self.start_time + TIME_LIMIT
        self._timer = asyncio.create_task(self._deadline_watch())
        self._correct = 0
        self.screen = "menu"        # menu | select | confirm | slot_pick | end_confirm
        self.method = None          # method key, or "submit"
        self.slot = None
        self.selected = []
        self.last_result = None
        self.build()

    # ---- plumbing --------------------------------------------------------- #
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner.id:
            await interaction.response.send_message(
                "This isn't your game! Run `!mysteryblackjack` to start your own.", ephemeral=True
            )
            return False
        if time.time() >= self.deadline and not self.game_finished():
            await self.finish(interaction, reason="⏰ Your 30 minutes are up!")
            return False
        return True

    async def _deadline_watch(self):
        for minutes in sorted(WARNINGS, reverse=True):
            await asyncio.sleep(max(0, self.deadline - minutes * 60 - time.time()))
            if self.game_finished():
                return
            if self.message is not None:
                label = "1 minute" if minutes == 1 else f"{minutes} minutes"
                try:
                    await self.message.channel.send(
                        f"{self.owner.mention} ⏰ **{label} remaining** in your Mystery Blackjack game!")
                except discord.HTTPException:
                    pass
        await asyncio.sleep(max(0, self.deadline - time.time()))
        if not self.game_finished():
            await self.finish(reason="⏰ Your 30 minutes are up!")

    async def on_timeout(self):
        if not self.game_finished():
            await self.finish(reason="⏰ Your 30 minutes are up!")

    def game_finished(self):
        return self.cog.active.get(self.owner.id) is not self

    async def refresh(self, interaction):
        self.build()
        await interaction.response.edit_message(embed=self.make_embed(), view=self)

    def need(self):
        return SLOTS[self.slot] if self.method == "submit" else METHODS[self.method][2]

    def _btn(self, label, callback, style=discord.ButtonStyle.secondary, row=None,
             disabled=False, emoji=None):
        b = discord.ui.Button(label=label, style=style, row=row, disabled=disabled, emoji=emoji)
        b.callback = callback
        self.add_item(b)

    # ---- screen builders -------------------------------------------------- #
    def build(self):
        self.clear_items()
        g = self.game
        if self.screen == "menu":
            for key, (label, emoji, _n, _cd) in METHODS.items():
                cd = g.cooldowns[key]
                text = label if cd == 0 else f"{label} ({cd})"
                self._btn(text, partial(self.on_method, key), discord.ButtonStyle.primary,
                          row=0, disabled=cd > 0, emoji=emoji)
            can_submit = bool(g.free_slots()) and len(g.people_left()) >= min(
                SLOTS[s] for s in g.free_slots()) if g.free_slots() else False
            self._btn("Submit", self.on_submit, discord.ButtonStyle.success, row=1,
                      disabled=not can_submit, emoji="📝")
            self._btn("End Game", self.on_end, discord.ButtonStyle.danger, row=1, emoji="🏁")

        elif self.screen == "slot_pick":
            for s, size in SLOTS.items():
                self._btn(f"Slot {s} ({size})", partial(self.on_slot, s),
                          discord.ButtonStyle.primary, row=0,
                          disabled=(s in g.submissions or len(g.people_left()) < size))
            self._btn("Back", self.on_back, row=1, emoji="↩️")

        elif self.screen == "select":
            need = self.need()
            full = len(self.selected) >= need
            for i, name in enumerate(PEOPLE):
                picked = i in self.selected
                blocked = (
                    (self.method == "serum" and i in g.interrogated)
                    or (self.method == "submit" and i in g.used_people)
                )
                self._btn(
                    f"{chr(65 + i)} - {name}", partial(self.on_person, i),
                    discord.ButtonStyle.success if picked else discord.ButtonStyle.secondary,
                    row=i // 4, disabled=blocked or (full and not picked),
                )
            self._btn("Back", self.on_back, row=4, emoji="↩️")
            self._btn("Clear", self.on_clear, row=4, disabled=not self.selected)
            self._btn(f"Confirm ({len(self.selected)}/{need})", self.on_to_confirm,
                      discord.ButtonStyle.primary, row=4, disabled=len(self.selected) != need)

        elif self.screen == "confirm":
            self._btn("Confirm", self.on_confirm, discord.ButtonStyle.success, row=0, emoji="✅")
            self._btn("Back", self.on_back, row=0, emoji="↩️")

        elif self.screen == "end_confirm":
            self._btn("Yes, end the game", self.on_end_confirm, discord.ButtonStyle.danger,
                      row=0, emoji="🏁")
            self._btn("Back", self.on_back, row=0, emoji="↩️")

    # ---- embeds ----------------------------------------------------------- #
    def header(self):
        g = self.game
        return f"**Turn {g.turn}/{MAX_TURNS}** · {g.turns_left} turn(s) left"

    def make_embed(self):
        g = self.game
        e = discord.Embed(title="🃏 Mystery Blackjack", color=discord.Color.blurple())

        if self.screen == "menu":
            log = list(g.log)
            text = "\n".join(log) if log else "*No intel yet.*"
            while len(text) > 3000 and log:
                log.pop(0)
                text = "…\n" + "\n".join(log)
            e.description = f"{self.header()}\n\n**📓 Intel log**\n{text}"
            if self.last_result:
                e.add_field(name="Last result", value=self.last_result, inline=False)
            e.add_field(name="📝 Slots", value="\n".join(
                f"Slot {s} ({size}): " + (names(g.submissions[s]) if s in g.submissions else "*empty*")
                for s, size in SLOTS.items()), inline=False)
            e.add_field(name="⏱️ Cooldowns", value="\n".join(
                f"{METHODS[m][1]} {METHODS[m][0]}: " + ("✅ ready" if g.cooldowns[m] == 0
                                                         else f"⏳ {g.cooldowns[m]} turn(s)")
                for m in METHODS), inline=False)
            if g.turn == 0:
                e.add_field(name="How to play", value=(
                    f"{len(PEOPLE)} people each hold a hidden card (A–K). Find their values, then "
                    "**Submit** people into slots so each slot totals exactly **21** "
                    "(Aces = 1 or 11, J/Q/K = 10). Each person can only be used once.\n"
                    "Slots 1 & 2 need 2 people, Slots 3 & 4 need 3, Slot 5 needs 4.\n"
                    f"Every action, Submit included, costs 1 turn. You have {MAX_TURNS}, and "
                    f"the last one is still playable. You also have {TIME_LIMIT // 60} minutes "
                    "from now. Everything is graded and revealed when the game ends.\n"
                    "You'll get warnings at 15, 10, 5 and 1 minute remaining."), inline=False)

        elif self.screen == "slot_pick":
            e.description = f"{self.header()}\n\n**📝 Submit:** pick a slot to fill."
            e.add_field(name="Slots", value="\n".join(
                f"Slot {s} ({size} people): " + ("✅ submitted" if s in g.submissions else "*empty*")
                for s, size in SLOTS.items()), inline=False)

        elif self.screen == "select":
            label = "Submit" if self.method == "submit" else METHODS[self.method][0]
            extra = f" into **Slot {self.slot}**" if self.method == "submit" else ""
            e.description = (f"{self.header()}\n\n**{label}:** select exactly **{self.need()}** "
                             f"person(s){extra}.\n\nSelected: "
                             + (names(self.selected) if self.selected else "*none*"))
            if self.method == "serum" and g.interrogated:
                e.set_footer(text="Interrogated people can't be given Truth Serum.")
            if self.method == "submit":
                e.set_footer(text="People already submitted are greyed out.")

        elif self.screen == "confirm":
            e.color = discord.Color.gold()
            e.description = f"{self.header()}\n\n{self.confirm_text()}\n\nThis will use **1 turn**."
            if self.method in METHODS:
                e.description += f" Cooldown afterwards: **{METHODS[self.method][3]}** turn(s)."
            else:
                e.description += " **A submitted slot can't be changed.**"

        elif self.screen == "end_confirm":
            e.color = discord.Color.red()
            e.description = ("End the game now? Your submitted slots will be graded and "
                             "unused turns are lost.")
        return e

    def confirm_text(self):
        if self.method == "submit":
            return f"Submit {names(self.selected)} into **Slot {self.slot}**?"
        verb = {
            "sum": "Add up the cards of", "parity": "Check odd/even/face for",
            "compare": "Compare", "interrogate": "Interrogate", "serum": "Give Truth Serum to",
        }[self.method]
        return f"{verb} {names(self.selected)}?"

    # ---- callbacks -------------------------------------------------------- #
    async def on_method(self, key, interaction):
        self.method, self.selected, self.screen = key, [], "select"
        await self.refresh(interaction)

    async def on_submit(self, interaction):
        self.method, self.selected, self.slot, self.screen = "submit", [], None, "slot_pick"
        await self.refresh(interaction)

    async def on_slot(self, slot, interaction):
        self.slot, self.selected, self.screen = slot, [], "select"
        await self.refresh(interaction)

    async def on_person(self, idx, interaction):
        if idx in self.selected:
            self.selected.remove(idx)
        elif len(self.selected) < self.need():
            self.selected.append(idx)
        await self.refresh(interaction)

    async def on_clear(self, interaction):
        self.selected = []
        await self.refresh(interaction)

    async def on_to_confirm(self, interaction):
        self.screen = "confirm"
        await self.refresh(interaction)

    async def on_end(self, interaction):
        self.screen = "end_confirm"
        await self.refresh(interaction)

    async def on_back(self, interaction):
        if self.screen == "confirm":
            self.screen = "select"
        elif self.screen == "select":
            if self.method == "submit":
                self.screen, self.selected = "slot_pick", []
            else:
                self.screen, self.selected, self.method = "menu", [], None
        else:  # slot_pick / end_confirm
            self.screen, self.selected, self.method, self.slot = "menu", [], None, None
        await self.refresh(interaction)

    async def on_end_confirm(self, interaction):
        await self.finish(interaction, reason="🏁 You ended the game.")

    async def on_confirm(self, interaction):
        g = self.game
        sel = list(self.selected)
        n = g.turn + 1  # the turn number this action will occupy

        if self.method == "sum":
            total = 0
            for i in sel:
                total += random.choice((1, 11)) if g.ranks[i] == 0 else base_value(g.ranks[i])
            result = f"SUM of {names(sel)} = **{total}**"
        elif self.method == "parity":
            result = f"**{PEOPLE[sel[0]]}** is **{parity_of(g.ranks[sel[0]])}**"
        elif self.method == "compare":
            a, b = sel

            def val(i):
                r = g.ranks[i]
                if r == 0 and ACE_RANDOM_IN_COMPARE:
                    return random.choice((1, 11))
                return base_value(r)
            va, vb = val(a), val(b)
            if va == vb:
                result = f"**{PEOPLE[a]}** and **{PEOPLE[b]}** are **equal**"
            else:
                big, small = (a, b) if va > vb else (b, a)
                result = f"**{PEOPLE[big]}** is **bigger** than **{PEOPLE[small]}**"
        elif self.method == "interrogate":
            i = sel[0]
            g.interrogated.add(i)
            truth = g.ranks[i]
            if random.random() < 0.5:
                claim = random.choice([r for r in range(NUM_RANKS) if r != truth])
            else:
                claim = truth
            result = f"**{PEOPLE[i]}** says their card is **{RANK_LABELS[claim]}** 🕵️"
        elif self.method == "serum":
            i = sel[0]
            result = f"**{PEOPLE[i]}** reveals their card: **{RANK_LABELS[g.ranks[i]]}** 💉"
        else:  # submit - never reveal values or correctness
            g.submissions[self.slot] = sel
            g.used_people.update(sel)
            result = f"Submitted **Slot {self.slot}**: {names(sel)}"

        g.spend_turn(self.method)
        g.log.append(f"`T{n}` {result}")
        self.last_result = result
        self.screen, self.selected, self.method, self.slot = "menu", [], None, None

        if g.over:
            reason = ("✅ All slots submitted." if len(g.submissions) == len(SLOTS)
                      else f"⏰ Turn {MAX_TURNS} is over.")
            await self.finish(interaction, reason=reason)
        else:
            await self.refresh(interaction)

    # ---- ending ----------------------------------------------------------- #
    def results_embed(self, reason, elapsed):
        g = self.game
        e = discord.Embed(title="🃏 Mystery Blackjack - Final Results", color=discord.Color.green())
        correct = 0
        for s, size in SLOTS.items():
            if s in g.submissions:
                idxs = g.submissions[s]
                cards = ", ".join(f"{PEOPLE[i]} ({RANK_LABELS[g.ranks[i]]})" for i in idxs)
                total = best_total([g.ranks[i] for i in idxs])
                ok = total == 21
                correct += ok
                e.add_field(name=f"Slot {s} ({size})",
                            value=f"{cards}\nTotal: **{total}** {'✅ 21!' if ok else '❌'}",
                            inline=False)
            else:
                e.add_field(name=f"Slot {s} ({size})", value="*Not submitted* ❌", inline=False)
        e.add_field(name="🔎 Everyone's cards", value="\n".join(
            f"`{chr(65 + i)}` {PEOPLE[i]}: **{RANK_LABELS[g.ranks[i]]}**"
            + (" *(used)*" if i in g.used_people else "")
            for i in range(len(PEOPLE))), inline=False)
        e.description = (f"{reason}\n\n**{self.owner.display_name}** filled "
                         f"**{correct}/{len(SLOTS)}** slots with exactly 21 in "
                         f"**{fmt_time(elapsed)}**.")
        e.set_footer(text=f"Turns used: {g.turn}/{MAX_TURNS} · Game seed: {g.seed}")
        self._correct = correct
        return e

    async def finish(self, interaction=None, reason=""):
        if self.game_finished():
            return
        self.cog.active.pop(self.owner.id, None)
        if self._timer is not asyncio.current_task():
            self._timer.cancel()
        elapsed = min(time.time() - self.start_time, TIME_LIMIT)
        embed = self.results_embed(reason, elapsed)
        self.stop()
        if interaction is not None:
            await interaction.response.edit_message(embed=embed, view=None)
        elif self.message is not None:
            try:
                await self.message.edit(embed=embed, view=None)
            except discord.HTTPException:
                pass


# --------------------------------------------------------------------------- #
# COG
# --------------------------------------------------------------------------- #
class MysteryBlackjack(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.active = {}                      # user id -> GameView

    # ---- commands --------------------------------------------------------- #
    @commands.command(name="mysteryblackjack", aliases=["mysterybj", "mbj"])
    async def mysteryblackjack(self, ctx: commands.Context):
        if ctx.author.id in self.active:
            return await ctx.send("You already have a game running! Finish it first.")

        seed = secrets.randbits(64)           # every game gets its own seed (and its own deal)
        game = Game(deal(seed), seed)
        view = GameView(self, game, ctx.author)
        self.active[ctx.author.id] = view

        dest = ctx
        if PLAY_IN_DM:
            try:
                dest = await ctx.author.create_dm()
                await ctx.send("📬 Check your DMs - your game has started!")
            except discord.HTTPException:
                self.active.pop(ctx.author.id, None)
                return await ctx.send("I couldn't DM you. Enable DMs from server members and retry.")
        view.message = await dest.send(embed=view.make_embed(), view=view)

    def cog_unload(self):
        for view in list(self.active.values()):
            view.stop()


async def setup(bot):
    await bot.add_cog(MysteryBlackjack(bot))
