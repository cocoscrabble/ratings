"""The tournament performance rating (RatingsCalculator.performance_rating).

An output, not an input: nothing rates from it, which is why it can be computed
for frozen tournaments from their milestone history. What has to hold is that
it means what it says: the starting rating at which the tournament would have
left the player where they began.
"""

import unittest

from coco_ratings.core import GameResult, Player, RatingsCalculator
from coco_ratings.core.types import BYE


def player(name, rating, deviation=80.0):
    # Established players, so the multiplier and seeding do not get in the way.
    return Player(name, init_rating=rating, init_rating_deviation=deviation,
                  career_games=300)


def play(a, b, a_score, b_score, rnd=1):
    a.games.append(GameResult(rnd, b, a_score, b_score))
    b.games.append(GameResult(rnd, a, b_score, a_score))


class PerformanceRatingTest(unittest.TestCase):
    def setUp(self):
        self.calc = RatingsCalculator()
        self.me = player("me", 1600)
        self.strong = player("strong", 1800, deviation=60.0)
        self.weak = player("weak", 1400, deviation=120.0)
        play(self.me, self.strong, 420, 400)
        play(self.me, self.weak, 380, 410, rnd=2)

    def test_it_is_the_weighted_mean_of_the_game_performances(self):
        beta, tau = self.calc.beta, self.calc.tau
        terms = [
            (1800 + beta * 20, beta**2 * tau**2 + 60.0**2),
            (1400 + beta * -30, beta**2 * tau**2 + 120.0**2),
        ]
        expected = sum(nu / rho for nu, rho in terms) / sum(1 / rho for _, rho in terms)
        self.assertAlmostEqual(self.calc.performance_rating(self.me), expected)

    def test_starting_at_it_leaves_the_rating_unchanged(self):
        """The defining property: performance is the fixed point."""
        perf = self.calc.performance_rating(self.me)
        self.me.set_init_rating(perf, 80.0)
        self.calc.calc_new_rating_for_player(self.me)
        self.assertEqual(self.me.new_rating, round(perf))

    def test_the_rating_moves_towards_it(self):
        perf = self.calc.performance_rating(self.me)
        self.calc.calc_new_rating_for_player(self.me)
        self.assertEqual(self.me.new_rating > 1600, perf > 1600)

    def test_byes_and_forfeits_do_not_count(self):
        before = self.calc.performance_rating(self.me)
        self.me.games.append(GameResult(3, BYE, 50, 0))
        self.me.games.append(GameResult(4, self.weak, 0, 100))  # forfeit shape
        self.assertAlmostEqual(self.calc.performance_rating(self.me), before)

    def test_no_counted_games_is_none(self):
        lonely = player("lonely", 1500)
        lonely.games.append(GameResult(1, BYE, 50, 0))
        self.assertIsNone(self.calc.performance_rating(lonely))

    def test_it_changes_nothing(self):
        """An output only: computing it must not touch the player."""
        state = (self.me.init_rating, self.me.new_rating, self.me.init_rating_deviation)
        self.calc.performance_rating(self.me)
        self.assertEqual(
            (self.me.init_rating, self.me.new_rating, self.me.init_rating_deviation),
            state,
        )


class FrozenPerformanceTest(unittest.TestCase):
    """Frozen tournaments are never re-rated, but still report performance."""

    def test_every_published_result_has_one(self):
        from coco_ratings import paths
        from coco_ratings.milestone import Milestone
        from coco_ratings.pipeline import process_old_results

        milestone = Milestone.load(paths.MILESTONE_DIR)
        db, _ = process_old_results(quiet=True, milestone=milestone)
        reports = [r for reps in db.report.values() for r in reps.values()]
        frozen = set(milestone.frozen_filenames)
        self.assertTrue(any(t in frozen for reps in db.report.values() for t in reps))
        self.assertEqual([r for r in reports if r.performance is None], [])


class PublishedPrecisionTest(unittest.TestCase):
    def test_deviation_places_rounds_only_for_the_performance(self):
        calc = RatingsCalculator()
        me = player("me", 1600)
        other = player("other", 1700, deviation=81.23456)
        play(me, other, 400, 390)
        rounded = player("rounded", 1700, deviation=81.23)
        me2 = player("me2", 1600)
        play(me2, rounded, 400, 390)
        self.assertAlmostEqual(
            calc.performance_rating(me, deviation_places=2),
            calc.performance_rating(me2),
        )


class FloorTest(unittest.TestCase):
    def test_never_below_the_rating_floor(self):
        from coco_ratings.core.calculator import RATING_FLOOR

        calc = RatingsCalculator()
        weak = player("weak", 400)
        opponent = player("opponent", 420)
        play(weak, opponent, 150, 500)  # lost by 350: 420 - 5 * 350 is far below
        self.assertEqual(calc.performance_rating(weak), RATING_FLOOR)
        # The rating itself already had this floor.
        calc.calc_new_rating_for_player(weak)
        self.assertGreaterEqual(weak.new_rating, RATING_FLOOR)
