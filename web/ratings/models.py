"""Relational projection of the ratings computed from results/.

Everything here is rebuilt by the build_db management command; results/ remains
the source of truth. Player identity lives in the players app (players.Player);
CurrentRating and TournamentResult are pure projections keyed to it, which
build_db truncates and rebuilds (matching engine output to players by name).
"""

from django.db import models
from django.urls import reverse


class Tournament(models.Model):
    """One tournament, from data/tournaments.csv."""

    # filename is the join key / prefix used throughout results/, and doubles as
    # the URL slug (already a unique, stable, hyphenated identifier).
    filename = models.CharField(max_length=200, unique=True)
    fancy_name = models.CharField(max_length=300, blank=True)
    division = models.CharField(max_length=100, blank=True)
    city = models.CharField(max_length=200, blank=True)
    date = models.DateField()
    # Tie-break for same-day tournaments, from tournaments.csv's Order column.
    # The engine rates them in this order, so the site must display them in it
    # too — otherwise a player's history shows one row's new_rating not
    # matching the next row's old_rating.
    order = models.IntegerField(default=0)
    # Which system produced it, from data/sources.csv: "baxter:<division public
    # id>" (baxter:d_3hf7wa1c), or blank for a tournament a human added. This is how
    # Baxter finds the official result of one of its divisions in the ratings
    # feed (../baxter/plans/PLAN_RATINGS_INTERCHANGE.md §3).
    source = models.CharField(max_length=64, blank=True)

    class Meta:
        ordering = ["date", "order", "filename"]

    @property
    def slug(self):
        return self.filename

    def get_absolute_url(self):
        return reverse("ratings:tournament_detail", kwargs={"slug": self.filename})

    def __str__(self):
        name = self.fancy_name or self.filename
        if self.division:
            return f"{name}: {self.division}"
        return name


class CurrentRating(models.Model):
    """A player's latest standing after replaying the whole history (1:1)."""

    # related_name avoids clashing with players.Player.current_rating (the
    # published-rating property); this is the *computed* rating.
    player = models.OneToOneField(
        "players.Player", on_delete=models.CASCADE, related_name="computed_rating"
    )
    rating = models.IntegerField()
    deviation = models.FloatField()
    # Every game in the player's record, byes and forfeits included: the count
    # people are shown.
    career_games = models.IntegerField()
    # Played games only: the count the rating formula reads (its multiplier),
    # and what Baxter's live projection needs. See ../baxter/plans/
    # PLAN_UNPLAYED_GAMES.md decision 4.
    rated_games = models.IntegerField(default=0)
    last_played = models.DateField()

    class Meta:
        ordering = ["-rating"]

    def __str__(self):
        return f"{self.player.name}: {self.rating}"


class TournamentResult(models.Model):
    """A player's before/after numbers and record in one tournament."""

    player = models.ForeignKey(
        "players.Player", on_delete=models.CASCADE, related_name="tournament_results"
    )
    tournament = models.ForeignKey(
        Tournament, on_delete=models.CASCADE, related_name="results"
    )
    old_rating = models.IntegerField()
    new_rating = models.IntegerField()
    old_deviation = models.FloatField()
    new_deviation = models.FloatField()
    games = models.IntegerField()
    wins = models.FloatField()
    losses = models.FloatField()
    spread = models.IntegerField()
    # The tournament performance rating (RatingsCalculator.performance_rating):
    # the starting rating at which this tournament would have left the player
    # unchanged. Null when no game counted (all byes or forfeits).
    performance = models.IntegerField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["player", "tournament"], name="unique_player_tournament"
            )
        ]

    @property
    def rating_change(self):
        return self.new_rating - self.old_rating

    @property
    def record(self):
        """Win-loss record, e.g. "6-1" or "3.5-3.5" (ties count as half)."""

        def fmt(x):
            return str(int(x)) if x == int(x) else str(x)

        return f"{fmt(self.wins)}-{fmt(self.losses)}"

    def __str__(self):
        return f"{self.player.name} @ {self.tournament.filename}"
