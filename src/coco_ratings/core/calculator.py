"""The rating math: an implementation of the Norwegian rating system.

Pure computation over the :mod:`coco_ratings.core.types` data model — no file
I/O, no logging configuration, no imports outside the standard library. That is
deliberate and load-bearing: Baxter imports this to project live in-tournament
ratings, and must get the math without the file-format layer and without having
its own logging reconfigured. See ``plans/baxter-integration.md``.

Logging here is ordinary library logging, on a **module** logger: the messages
are emitted, and it is the *entry point's* job to decide whether anything
listens (``cli.main`` and the GUI attach the debug file handler; an importing
application inherits its own configuration).

The module logger matters. These messages fire once per player per rating run,
and Baxter runs this for a live projection that may be recomputed on every page
load — so it has to be able to quiet ``coco_ratings`` without silencing its own
logs. On the root logger, as this used to be, that was impossible.
"""

import logging
import math

# Module logger, not the root one: this is a library, and an application
# importing it must be able to quiet the engine without silencing itself.
logger = logging.getLogger(__name__)

# No rating goes below this, and no performance rating is reported below it
# either: a lopsided result against weak opposition can otherwise put a
# performance at 78, or below zero, beside ratings that cannot go under 300.
RATING_FLOOR = 300


class RatingsCalculator:
    """Class to organise ratings calculation code in one place."""

    def __init__(self, beta: float = 5):
        # tau is a tuning parameter to get as accurate results as
        # possible, and should be set up front. The value here is from
        # Taral Seierstad's rating system for Norwegian scrabble.
        self.tau = 90

        # beta is rating points per point of expected spread
        # eg, beta = 5, 100 ratings difference = 20 difference in
        # expected spread.
        # (Should we try varying beta based on ratings difference?)
        self.beta = beta

    def calc_initial_ratings(self, section):
        """Rate all unrated players in a section."""

        # Set pre-tournament rating to 1500 and deviation to 400 to start
        # Rerun the "calculate ratings for unrated players" part repeatedly,
        #   using the previously calculated rating as their initial rating
        #   until the output rating for these players equals the input rating

        # criteria for ratings convergence
        MAX_ITERATIONS = 50
        EPS = 0.0001

        # Manual seed
        MANUAL_SEED = 1500

        rated_opponent_sum = sum(p.init_rating for p in section.get_rated_players())
        rated_opponent_avg = rated_opponent_sum / len(section.get_players())
        if rated_opponent_avg < 300:
            logger.debug(
                "Rated player avg = %f; setting to manual seed", rated_opponent_avg
            )
            rated_opponent_avg = MANUAL_SEED

        converged = False
        iterations = 0
        while not converged and iterations < MAX_ITERATIONS:
            # converged is set to false in the loop below if any player's
            # rating changes in this iteration.
            converged = True

            for p in section.get_unrated_players():
                unrated_opps = [o for o in p.get_opponents() if o.is_unrated]
                if unrated_opps:
                    unrated_opps_pct = len(unrated_opps) / len(p.get_opponents())
                    if unrated_opps_pct >= 0.4:
                        p.set_init_rating(rated_opponent_avg)
                pre_rating = p.init_rating
                self.calc_new_rating_for_player(p)  # calculates rating as usual
                converged = converged and (abs(pre_rating - p.new_rating) < EPS)
                p.set_init_rating(p.new_rating)
                logger.debug(f"Rating unrated player {p}: {p.new_rating}")

            iterations = iterations + 1

    def _player_multiplier(self, player):
        # Calculate a multiplier based on initial ratings, then adjust it
        # based on career games.
        if player.init_rating > 2000:
            multiplier = 0.5
        elif player.init_rating > 1800:
            multiplier = 0.75
        else:
            multiplier = 1.0

        # Played games only: a bye or forfeit is no evidence of experience.
        games = player.rated_games
        if games < 200:
            multiplier = 1.0
        elif games > 1000:
            multiplier = 0.5
        elif games > 100:
            multiplier = min(multiplier, 1.0 - (games / 1800))

        return multiplier

    def _rated_terms(self, player, deviation_places=None):
        """``(game, rho, nu)`` for each of ``player``'s games the formula reads.

        ``rho`` is the game's uncertainty (opponent's deviation plus the spread
        noise) and ``nu`` its performance (opponent's rating plus the spread in
        rating points). One definition, shared by the rating itself and by
        :meth:`performance_rating`, so the two cannot disagree about which games
        count or how.

        ``deviation_places`` rounds each opponent's deviation first; the rating
        never does, so it is None there (see :meth:`performance_rating`).
        """
        tau = self.tau
        beta = self.beta
        terms = []
        for g in player.games:
            opponent = g.opponent
            # The zero-score test is also inside is_rated; it stays spelled out
            # here because Baxter builds GameResults itself for its live
            # projection, and must get this answer whatever it passes in.
            if (
                not g.is_rated
                or opponent == player
                or g.opp_score == 0
                or g.score == 0
            ):
                logger.debug("  skipping bye / forfeit")
                continue
            opponent_mu = opponent.init_rating
            opponent_sigma = opponent.init_rating_deviation
            if deviation_places is not None:
                opponent_sigma = round(opponent_sigma, deviation_places)
            g_rho = (beta**2) * (tau**2) + opponent_sigma**2
            g_nu = opponent_mu + (beta * g.spread)
            logger.debug(
                "  opp %s (μ=%.2f σ=%.2f) -> (ρ=%.2f ν=%.2f)",
                opponent.name,
                opponent_mu,
                opponent_sigma,
                g_rho,
                g_nu,
            )
            terms.append((g, g_rho, g_nu))
        return terms

    def performance_rating(self, player, deviation_places=None):
        """The player's tournament performance, or None if no game counted.

        The weighted mean of the per-game performances, ``Σ(ν/ρ) / Σ(1/ρ)``:
        the starting rating at which this tournament would have left the player
        exactly where they began. Since the rating change works out to
        ``σ'·Σ(1/ρ)·(performance − μ)``, a player gains rating precisely when
        their performance is above their starting rating (before the
        multiplier, which scales the change but never flips it).

        An **output** only. It reads the same inputs as the rating (opponents'
        starting ratings and deviations, the spreads) and changes nothing, so it
        can be computed for a frozen tournament from its milestone history as
        well as for one being rated now.

        ``deviation_places`` rounds opponents' deviations to the precision a
        caller publishes them at. The official record stores deviations to two
        places, and a frozen tournament's are read back from it, so computing
        from the published values is what makes a frozen tournament's
        performance identical to the one it had when it was rated.

        Never below ``RATING_FLOOR``, the floor ratings themselves have. (WGPO
        meets the same problem from the other side, scoring an all-loss
        tournament as 5% won; a spread-based performance stays finite, so a
        floor is all it needs.)
        """
        terms = self._rated_terms(player, deviation_places)
        if not terms:
            return None
        sum1 = sum(1 / rho for _, rho, _ in terms)
        sum2 = sum(nu / rho for _, rho, nu in terms)
        return max(sum2 / sum1, RATING_FLOOR)

    def calc_new_rating_for_player(self, player):
        """An implementation of the Norwegian rating system.

        Rates a single player based on spread.
        """

        mu = player.init_rating
        logger.debug(
            "rating %s: initial = %d, multiplier = %f",
            player.name,
            mu,
            self._player_multiplier(player),
        )

        # Deviation is adjusted for inactive time when player is loaded
        sigma = player.init_rating_deviation

        terms = self._rated_terms(player)
        rhos = [rho for _, rho, _ in terms]  # opponent uncertainty factor
        nus = [nu for _, _, nu in terms]  # performance rating by game
        games = [g for g, _, _ in terms]  # games considered for rating
        # sum of inverse of uncertainty factors (to find 'effective'
        # deviation)
        sum1 = sum(1 / rho for rho in rhos)
        # sum of (INDIVIDUAL perfrat divided by opponent's sigma)
        sum2 = sum(nu / rho for nu, rho in zip(nus, rhos))
        # take invsquare of original dev, add inv of new sum of devs,
        # flip it back to get 'effective sigmaPrime'
        invsigma_prime = (1.0 / (sigma**2)) + sum1
        sigma_prime = 1.0 / invsigma_prime
        # calculate new rating using NEW sigmaPrime
        mu_prime = sigma_prime * ((mu / (sigma**2)) + sum2)
        delta = mu_prime - mu
        multiplier = self._player_multiplier(player)
        mu_prime = mu + (delta * multiplier)

        # Debug per-game rating change
        logger.debug("Per game rating changes for %s", player.name)
        base = sigma_prime * (mu / (sigma**2))
        n_games = len(games)
        base_delta = (player.init_rating - base) / n_games if n_games else 0
        logger.debug(
            "  base from opp ratings: %.2f (%d games, baseline Δ = %.2f)",
            base,
            n_games,
            base_delta,
        )
        sum_d = 0
        for game, g_rho, g_nu in zip(games, rhos, nus):
            g_mu = sigma_prime * (g_nu / g_rho)
            base += g_mu
            d = g_mu - base_delta
            sum_d += d
            logger.debug(
                "  %20s (%4d): \t Δ %6.2f \t Σ %6.2f \t d %6.2f \t Σd %6.2f \t ",
                game.opponent.name,
                game.spread,
                g_mu,
                base,
                d,
                sum_d,
            )

        # muPrime = mu + change
        # Don't set rating lower than the floor
        logger.info("Rated %s: %f -> %f", player.name, player.init_rating, mu_prime)
        player.new_rating = max(round(mu_prime), RATING_FLOOR)

        # if (player.new_rating < 1000): #believes all lousy players can improve :))
        #  sigmaPrime += math.sqrt(1000 - player.new_rating)
        try:
            player.new_rating_deviation = round(math.sqrt(sigma_prime), 2)
            logger.info(
                "New deviation for %s: %f -> %f",
                player.name,
                player.init_rating_deviation,
                player.new_rating_deviation,
            )
        except ValueError:
            print("ERROR: sigmaPrime {0}".format(sigma_prime))
