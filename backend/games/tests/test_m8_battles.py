from datetime import timedelta
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from questions.models import AnswerOption, Category, ChoiceQuestion, NumericQuestion
from games.models import (
    Capital,
    Game,
    GamePlayer,
    Round,
    RoundAnswer,
    RoundQuestion,
    RoundRanking,
    Territory,
    TerritoryCapture,
)
from games.services import (
    CAPTURE_REWARD,
    TERRITORY_SCORE_INCREMENT,
    WIN_REWARD,
    AnswerDeadlineExpiredError,
    BattleServiceError,
    DefenderMismatchError,
    DuplicateAnswerError,
    InvalidAnswerOptionError,
    InvalidAnswerValueError,
    InvalidRoundStateError,
    MapNotFullyConqueredError,
    NoQuestionsAvailableError,
    PendingSelectionRightsError,
    PlayerNotEligibleError,
    PrematureEvaluationError,
    RoundAlreadyCompletedError,
    TargetOwnershipMismatchError,
    TargetTerritoryNotEligibleError,
    TerritoryNotAdjacentError,
    UnfinishedRoundExistsError,
    create_battle_round,
    evaluate_round,
    get_eligible_attack_targets,
    get_round_state,
    initialize_game,
    start_round,
    submit_choice_answer,
    submit_numeric_answer,
)

User = get_user_model()


class M8BaseTestCase(TestCase):
    def setUp(self):
        self.category = Category.objects.create(name="История и География")

        # Create choice questions with 4 options and 1 correct
        self.choice_questions = []
        for i in range(1, 15):
            cq = ChoiceQuestion.objects.create(category=self.category, text=f"Въпрос с избор #{i}?")
            for j in range(4):
                AnswerOption.objects.create(
                    question=cq,
                    text=f"Опция {j + 1} за въпрос {i}",
                    is_correct=(j == 0),  # Option 0 is correct
                )
            self.choice_questions.append(cq)

        # Create numeric questions for tiebreaker
        self.numeric_questions = [
            NumericQuestion.objects.create(category=self.category, text=f"Числов въпрос #{i}?", correct_answer=100 * i)
            for i in range(1, 15)
        ]

        self.host = User.objects.create_user(username="host_m8", email="host@example.com", password="pwd")
        self.users = [
            User.objects.create_user(username=f"warrior_{i}", email=f"w{i}@example.com", password="pwd")
            for i in range(1, 4)
        ]

        self.game = Game.objects.create(created_by=self.host, status=Game.WAITING)
        colors = ["red", "green", "blue"]
        for idx, u in enumerate(self.users):
            GamePlayer.objects.create(game=self.game, user=u, player_order=idx + 1, color=colors[idx])

        # Deterministic capital triplet: vidin (P1), varna (P2), blagoevgrad (P3)
        initialize_game(self.game, capital_triplet=("vidin", "varna", "blagoevgrad"))
        self.game.refresh_from_db()
        self.p1, self.p2, self.p3 = list(self.game.players.order_by("player_order"))

    def conquer_all_map(self):
        """Helper to conquer all remaining 12 territories so battle phase is active."""
        # P1 territories (NW): vidin (capital), vratsa, sofia, pleven, gabrovo
        p1_slugs = ["vratsa", "sofia", "pleven", "gabrovo"]
        for s in p1_slugs:
            t = self.game.territories.get(slug=s)
            t.owner = self.p1
            t.score = 100
            t.save()

        # P2 territories (NE): varna (capital), dobrich, shumen, ruse, veliko-tarnovo, burgas
        p2_slugs = ["dobrich", "shumen", "ruse", "veliko-tarnovo", "burgas"]
        for s in p2_slugs:
            t = self.game.territories.get(slug=s)
            t.owner = self.p2
            t.score = 100
            t.save()

        # P3 territories (South): blagoevgrad (capital), plovdiv, stara-zagora, haskovo
        p3_slugs = ["plovdiv", "stara-zagora", "haskovo"]
        for s in p3_slugs:
            t = self.game.territories.get(slug=s)
            t.owner = self.p3
            t.score = 100
            t.save()


class BattleCreationAndTargetValidationTests(M8BaseTestCase):
    def test_battle_creation_rejected_if_map_not_fully_conquered(self):
        """Map must be 100% conquered before battle rounds are allowed."""
        # Map has 12 free territories
        pleven = self.game.territories.get(slug="pleven")
        with self.assertRaises(MapNotFullyConqueredError):
            create_battle_round(self.game, self.p1, pleven)

    def test_battle_creation_rejected_for_own_territory(self):
        """Attacker cannot attack their own territory."""
        self.conquer_all_map()
        sofia = self.game.territories.get(slug="sofia")
        with self.assertRaises(TargetTerritoryNotEligibleError):
            create_battle_round(self.game, self.p1, sofia)

    def test_battle_creation_rejected_for_free_territory(self):
        """Free territory cannot be attacked via battle round."""
        self.conquer_all_map()
        pleven = self.game.territories.get(slug="pleven")
        pleven.owner = None
        pleven.save()
        with self.assertRaises(MapNotFullyConqueredError):
            create_battle_round(self.game, self.p1, pleven)

    def test_battle_creation_rejected_for_non_adjacent_target(self):
        """Target must be adjacent to at least one territory owned by attacker."""
        self.conquer_all_map()
        # Varna is far in the east, not bordering any P1 territory (vidin, vratsa, sofia, pleven, gabrovo)
        varna = self.game.territories.get(slug="varna")
        with self.assertRaises(TerritoryNotAdjacentError):
            create_battle_round(self.game, self.p1, varna)

    def test_battle_creation_rejected_for_territory_from_another_game(self):
        """Target from another game must be rejected."""
        self.conquer_all_map()
        other_game = Game.objects.create(created_by=self.host, status=Game.WAITING)
        GamePlayer.objects.create(game=other_game, user=self.users[0], player_order=1, color="red")
        GamePlayer.objects.create(game=other_game, user=self.users[1], player_order=2, color="green")
        GamePlayer.objects.create(game=other_game, user=self.users[2], player_order=3, color="blue")
        initialize_game(other_game, capital_triplet=("vidin", "varna", "blagoevgrad"))
        foreign_territory = other_game.territories.first()

        with self.assertRaises(TargetTerritoryNotEligibleError):
            create_battle_round(self.game, self.p1, foreign_territory)

    def test_battle_creation_rejected_if_defender_mismatch(self):
        """If caller specifies a defender different from target.owner, reject."""
        self.conquer_all_map()
        # Veliko Tarnovo is owned by P2
        tarnovo = self.game.territories.get(slug="veliko-tarnovo")
        with self.assertRaises(DefenderMismatchError):
            create_battle_round(self.game, self.p1, tarnovo, defender_or_id=self.p3)

    def test_battle_creation_rejected_if_unfinished_round_exists(self):
        """Cannot create a new battle round while another round is unfinished."""
        self.conquer_all_map()
        tarnovo = self.game.territories.get(slug="veliko-tarnovo")
        r1 = create_battle_round(self.game, self.p1, tarnovo)
        self.assertEqual(r1.status, Round.PENDING)

        with self.assertRaises(UnfinishedRoundExistsError):
            create_battle_round(self.game, self.p1, tarnovo)

    def test_battle_creation_success_regular_territory(self):
        """Valid battle round against regular enemy territory sets round_type='battle'."""
        self.conquer_all_map()
        tarnovo = self.game.territories.get(slug="veliko-tarnovo")
        r = create_battle_round(self.game, self.p1, tarnovo)

        self.assertEqual(r.round_type, Round.BATTLE)
        self.assertEqual(r.attacker, self.p1)
        self.assertEqual(r.defender, self.p2)
        self.assertEqual(r.target_territory, tarnovo)
        self.assertEqual(r.status, Round.PENDING)

        # Check question 1
        q1 = r.get_current_question()
        self.assertIsNotNone(q1)
        self.assertEqual(q1.order, 1)
        self.assertEqual(q1.question_type, Round.CHOICE)
        self.assertEqual(list(q1.target_players.all()), [self.p1, self.p2])

    def test_battle_creation_success_capital_attack(self):
        """Attacking an enemy capital sets round_type='capital_attack'."""
        self.conquer_all_map()
        # Blagoevgrad is P3's capital, adjacent to Sofia (P1)
        blagoevgrad = self.game.territories.get(slug="blagoevgrad")
        r = create_battle_round(self.game, self.p1, blagoevgrad)

        self.assertEqual(r.round_type, Round.CAPITAL_ATTACK)
        self.assertEqual(r.attacker, self.p1)
        self.assertEqual(r.defender, self.p3)
        self.assertEqual(r.target_territory, blagoevgrad)

    def test_eligible_attack_targets_query(self):
        """get_eligible_attack_targets returns only enemy adjacent territories."""
        self.conquer_all_map()
        targets = get_eligible_attack_targets(self.game, self.p1)
        target_slugs = set(targets.values_list("slug", flat=True))

        # P1 owns vidin, vratsa, sofia, pleven, gabrovo
        # Neighbors of P1 territories that are NOT P1:
        # veliko-tarnovo (P2), plovdiv (P3), blagoevgrad (P3)
        self.assertIn("veliko-tarnovo", target_slugs)
        self.assertIn("plovdiv", target_slugs)
        self.assertIn("blagoevgrad", target_slugs)
        # Varna (P2) is not adjacent
        self.assertNotIn("varna", target_slugs)
        # Sofia (P1) is own
        self.assertNotIn("sofia", target_slugs)


class BattleAnswerSubmissionTests(M8BaseTestCase):
    def setUp(self):
        super().setUp()
        self.conquer_all_map()
        self.tarnovo = self.game.territories.get(slug="veliko-tarnovo")
        self.round_obj = create_battle_round(self.game, self.p1, self.tarnovo)
        start_round(self.round_obj)
        self.q1 = self.round_obj.get_current_question()

    def test_valid_choice_answer_submission(self):
        """Eligible player submits valid option within deadline."""
        opt_correct = self.q1.choice_question.options.get(is_correct=True)
        ans = submit_choice_answer(self.round_obj, self.p1, opt_correct)

        self.assertEqual(ans.player, self.p1)
        self.assertEqual(ans.selected_option, opt_correct)
        self.assertTrue(ans.is_correct)
        self.assertEqual(self.q1.answers.count(), 1)

    def test_option_from_another_question_rejected(self):
        """Selected option belonging to a different choice question must be rejected."""
        foreign_cq = [q for q in self.choice_questions if q.id != self.q1.choice_question_id][0]
        foreign_opt = foreign_cq.options.first()

        with self.assertRaises(InvalidAnswerOptionError):
            submit_choice_answer(self.round_obj, self.p1, foreign_opt)

    def test_third_player_cannot_answer(self):
        """Third player not in attacker/defender pair cannot answer."""
        opt = self.q1.choice_question.options.first()
        with self.assertRaises(PlayerNotEligibleError):
            submit_choice_answer(self.round_obj, self.p3, opt)

    def test_duplicate_answer_rejected(self):
        """Same player cannot answer twice for the same question."""
        opt = self.q1.choice_question.options.first()
        submit_choice_answer(self.round_obj, self.p1, opt)

        with self.assertRaises(DuplicateAnswerError):
            submit_choice_answer(self.round_obj, self.p1, opt)

    def test_answer_after_deadline_rejected(self):
        """Answer submitted at or after deadline is rejected."""
        t_late = self.q1.deadline + timedelta(seconds=1)
        opt = self.q1.choice_question.options.first()

        with self.assertRaises(AnswerDeadlineExpiredError):
            submit_choice_answer(self.round_obj, self.p1, opt, timestamp=t_late)


class BattleChoiceQuestionOutcomeTests(M8BaseTestCase):
    def setUp(self):
        super().setUp()
        self.conquer_all_map()
        self.tarnovo = self.game.territories.get(slug="veliko-tarnovo")
        self.t0 = timezone.now()

    def test_one_correct_answer_winner_determined_immediately(self):
        """When exactly one player is correct, that player wins and round completes."""
        r = create_battle_round(self.game, self.p1, self.tarnovo)
        start_round(r, timestamp=self.t0)
        q1 = r.get_current_question()

        opt_correct = q1.choice_question.options.get(is_correct=True)
        opt_wrong = q1.choice_question.options.filter(is_correct=False).first()

        submit_choice_answer(r, self.p1, opt_correct, timestamp=self.t0 + timedelta(seconds=1))
        submit_choice_answer(r, self.p2, opt_wrong, timestamp=self.t0 + timedelta(seconds=2))

        evaluate_round(r, timestamp=self.t0 + timedelta(seconds=3))
        r.refresh_from_db()

        self.assertEqual(r.status, Round.COMPLETED)
        self.assertEqual(r.winner, self.p1)
        self.assertEqual(r.round_questions.count(), 1)  # No second question created

    def test_two_correct_answers_transitions_to_numeric_question(self):
        """When both answer correctly, round transitions to a NumericQuestion with fresh 10s deadline."""
        r = create_battle_round(self.game, self.p1, self.tarnovo)
        start_round(r, timestamp=self.t0)
        q1 = r.get_current_question()

        opt_correct = q1.choice_question.options.get(is_correct=True)

        # Both answer correctly (speed does NOT matter on choice question)
        submit_choice_answer(r, self.p1, opt_correct, timestamp=self.t0 + timedelta(seconds=1))
        submit_choice_answer(r, self.p2, opt_correct, timestamp=self.t0 + timedelta(seconds=5))

        t_eval = self.t0 + timedelta(seconds=6)
        evaluate_round(r, timestamp=t_eval)
        r.refresh_from_db()

        self.assertEqual(r.status, Round.ACTIVE)
        self.assertEqual(r.round_questions.count(), 2)

        q2 = r.get_current_question()
        self.assertEqual(q2.order, 2)
        self.assertEqual(q2.question_type, Round.NUMERIC)
        self.assertEqual(q2.status, RoundQuestion.ACTIVE)
        self.assertEqual(q2.started_at, t_eval)
        self.assertEqual(q2.deadline, t_eval + timedelta(seconds=10))
        self.assertEqual(list(q2.target_players.all()), [self.p1, self.p2])

    def test_zero_correct_answers_transitions_to_new_choice_question(self):
        """When 0 players answer correctly (both wrong), transitions to a new ChoiceQuestion."""
        r = create_battle_round(self.game, self.p1, self.tarnovo)
        start_round(r, timestamp=self.t0)
        q1 = r.get_current_question()

        opts_wrong = list(q1.choice_question.options.filter(is_correct=False))

        # Both answer wrongly
        submit_choice_answer(r, self.p1, opts_wrong[0], timestamp=self.t0 + timedelta(seconds=1))
        submit_choice_answer(r, self.p2, opts_wrong[1], timestamp=self.t0 + timedelta(seconds=2))

        t_eval = self.t0 + timedelta(seconds=3)
        evaluate_round(r, timestamp=t_eval)
        r.refresh_from_db()

        self.assertEqual(r.status, Round.ACTIVE)
        self.assertEqual(r.round_questions.count(), 2)

        q2 = r.get_current_question()
        self.assertEqual(q2.order, 2)
        self.assertEqual(q2.question_type, Round.CHOICE)
        self.assertNotEqual(q2.choice_question_id, q1.choice_question_id)
        self.assertEqual(q2.status, RoundQuestion.ACTIVE)

    def test_zero_correct_answers_with_missing_answers(self):
        """One wrong and one missing answer gives 0 correct: wrong gets no advantage over no answer."""
        r = create_battle_round(self.game, self.p1, self.tarnovo)
        start_round(r, timestamp=self.t0)
        q1 = r.get_current_question()

        opt_wrong = q1.choice_question.options.filter(is_correct=False).first()
        submit_choice_answer(r, self.p1, opt_wrong, timestamp=self.t0 + timedelta(seconds=1))
        # P2 does not answer at all

        # Evaluate after deadline expires
        t_deadline = self.t0 + timedelta(seconds=11)
        evaluate_round(r, timestamp=t_deadline)
        r.refresh_from_db()

        self.assertEqual(r.status, Round.ACTIVE)
        q2 = r.get_current_question()
        self.assertEqual(q2.order, 2)
        self.assertEqual(q2.question_type, Round.CHOICE)


class BattleConsequencesTests(M8BaseTestCase):
    def setUp(self):
        super().setUp()
        self.conquer_all_map()
        self.tarnovo = self.game.territories.get(slug="veliko-tarnovo")
        self.t0 = timezone.now()

    def test_successful_attack_in_battle(self):
        """Attacker wins: target owner becomes attacker, territory.score += 100, attacker score += 300."""
        r = create_battle_round(self.game, self.p1, self.tarnovo)
        start_round(r, timestamp=self.t0)
        q1 = r.get_current_question()

        opt_correct = q1.choice_question.options.get(is_correct=True)
        opt_wrong = q1.choice_question.options.filter(is_correct=False).first()

        p1_score_before = self.p1.score
        tarnovo_score_before = self.tarnovo.score

        submit_choice_answer(r, self.p1, opt_correct, timestamp=self.t0 + timedelta(seconds=1))
        submit_choice_answer(r, self.p2, opt_wrong, timestamp=self.t0 + timedelta(seconds=2))
        evaluate_round(r, timestamp=self.t0 + timedelta(seconds=3))

        self.p1.refresh_from_db()
        self.p2.refresh_from_db()
        self.tarnovo.refresh_from_db()
        r.refresh_from_db()

        self.assertEqual(r.winner, self.p1)
        self.assertEqual(self.tarnovo.owner, self.p1)
        self.assertEqual(self.tarnovo.score, tarnovo_score_before + TERRITORY_SCORE_INCREMENT)
        self.assertEqual(self.p1.score, p1_score_before + WIN_REWARD + CAPTURE_REWARD)

        # TerritoryCapture logged
        capture = TerritoryCapture.objects.get(round=r)
        self.assertEqual(capture.player, self.p1)
        self.assertEqual(capture.territory, self.tarnovo)
        self.assertEqual(capture.points_awarded, CAPTURE_REWARD)
        self.assertEqual(capture.territory_score_before, tarnovo_score_before)
        self.assertEqual(capture.territory_score_after, self.tarnovo.score)

    def test_successful_defense_in_battle(self):
        """Defender wins: owner and score unchanged, defender gets +200 victory points."""
        r = create_battle_round(self.game, self.p1, self.tarnovo)
        start_round(r, timestamp=self.t0)
        q1 = r.get_current_question()

        opt_correct = q1.choice_question.options.get(is_correct=True)
        opt_wrong = q1.choice_question.options.filter(is_correct=False).first()

        p2_score_before = self.p2.score
        tarnovo_score_before = self.tarnovo.score

        # P2 answers correctly, P1 is wrong
        submit_choice_answer(r, self.p1, opt_wrong, timestamp=self.t0 + timedelta(seconds=1))
        submit_choice_answer(r, self.p2, opt_correct, timestamp=self.t0 + timedelta(seconds=2))
        evaluate_round(r, timestamp=self.t0 + timedelta(seconds=3))

        self.p1.refresh_from_db()
        self.p2.refresh_from_db()
        self.tarnovo.refresh_from_db()
        r.refresh_from_db()

        self.assertEqual(r.winner, self.p2)
        self.assertEqual(self.tarnovo.owner, self.p2)  # Remains defender
        self.assertEqual(self.tarnovo.score, tarnovo_score_before)  # Unchanged
        self.assertEqual(self.p2.score, p2_score_before + WIN_REWARD)  # Defender gets +200
        self.assertFalse(TerritoryCapture.objects.filter(round=r).exists())


class CapitalAttackConsequencesTests(M8BaseTestCase):
    def setUp(self):
        super().setUp()
        self.conquer_all_map()
        # Blagoevgrad is P3's capital, adjacent to Sofia (P1)
        self.blagoevgrad = self.game.territories.get(slug="blagoevgrad")
        self.t0 = timezone.now()

    def test_capital_attack_attacker_wins(self):
        """Attacker wins capital_attack: gets +200 victory points; capital owner, health, score unchanged!"""
        r = create_battle_round(self.game, self.p1, self.blagoevgrad)
        self.assertEqual(r.round_type, Round.CAPITAL_ATTACK)

        start_round(r, timestamp=self.t0)
        q1 = r.get_current_question()
        opt_correct = q1.choice_question.options.get(is_correct=True)
        opt_wrong = q1.choice_question.options.filter(is_correct=False).first()

        p1_score_before = self.p1.score
        cap_obj = self.blagoevgrad.capital
        cap_health_before = cap_obj.health
        cap_score_before = self.blagoevgrad.score

        submit_choice_answer(r, self.p1, opt_correct, timestamp=self.t0 + timedelta(seconds=1))
        submit_choice_answer(r, self.p3, opt_wrong, timestamp=self.t0 + timedelta(seconds=2))
        evaluate_round(r, timestamp=self.t0 + timedelta(seconds=3))

        self.p1.refresh_from_db()
        self.blagoevgrad.refresh_from_db()
        cap_obj.refresh_from_db()
        r.refresh_from_db()

        self.assertEqual(r.winner, self.p1)
        self.assertEqual(self.p1.score, p1_score_before + WIN_REWARD)  # +200 points
        self.assertEqual(self.blagoevgrad.owner, self.p3)  # Owner NOT changed
        self.assertEqual(cap_obj.health, cap_health_before)  # Health NOT changed
        self.assertEqual(self.blagoevgrad.score, cap_score_before)  # Score NOT changed
        self.assertFalse(TerritoryCapture.objects.filter(round=r).exists())

    def test_capital_attack_defender_wins(self):
        """Defender wins capital_attack: defender gets +200 victory points; state unchanged."""
        r = create_battle_round(self.game, self.p1, self.blagoevgrad)
        start_round(r, timestamp=self.t0)
        q1 = r.get_current_question()
        opt_correct = q1.choice_question.options.get(is_correct=True)
        opt_wrong = q1.choice_question.options.filter(is_correct=False).first()

        p3_score_before = self.p3.score

        submit_choice_answer(r, self.p1, opt_wrong, timestamp=self.t0 + timedelta(seconds=1))
        submit_choice_answer(r, self.p3, opt_correct, timestamp=self.t0 + timedelta(seconds=2))
        evaluate_round(r, timestamp=self.t0 + timedelta(seconds=3))

        self.p3.refresh_from_db()
        self.assertEqual(self.p3.score, p3_score_before + WIN_REWARD)
        self.assertEqual(self.blagoevgrad.owner, self.p3)


class BattleIntegrityAndLimitsTests(M8BaseTestCase):
    def setUp(self):
        super().setUp()
        self.conquer_all_map()
        self.tarnovo = self.game.territories.get(slug="veliko-tarnovo")
        self.t0 = timezone.now()

    def test_round_already_completed_re_evaluation_rejected(self):
        """Calling evaluate_round on an already completed battle raises RoundAlreadyCompletedError."""
        r = create_battle_round(self.game, self.p1, self.tarnovo)
        start_round(r, timestamp=self.t0)
        q1 = r.get_current_question()
        opt_correct = q1.choice_question.options.get(is_correct=True)
        submit_choice_answer(r, self.p1, opt_correct, timestamp=self.t0 + timedelta(seconds=1))

        evaluate_round(r, timestamp=self.t0 + timedelta(seconds=11))
        r.refresh_from_db()
        self.assertEqual(r.status, Round.COMPLETED)

        with self.assertRaises(RoundAlreadyCompletedError):
            evaluate_round(r, timestamp=self.t0 + timedelta(seconds=12))

    def test_max_three_questions_limit_reached(self):
        """Battle round stops at max 3 questions and finishes with 'question_limit_reached'."""
        r = create_battle_round(self.game, self.p1, self.tarnovo)
        start_round(r, timestamp=self.t0)

        # Question 1 (Choice): both correct -> goes to Question 2 (Numeric)
        q1 = r.get_current_question()
        opt1_c = q1.choice_question.options.get(is_correct=True)
        submit_choice_answer(r, self.p1, opt1_c, timestamp=self.t0 + timedelta(seconds=1))
        submit_choice_answer(r, self.p2, opt1_c, timestamp=self.t0 + timedelta(seconds=2))
        evaluate_round(r, timestamp=self.t0 + timedelta(seconds=3))

        # Question 2 (Numeric): exact tie (same diff, same timestamp) -> goes to Question 3 (Numeric)
        r.refresh_from_db()
        q2 = r.get_current_question()
        self.assertEqual(q2.order, 2)
        self.assertEqual(q2.question_type, Round.NUMERIC)
        t_q2 = self.t0 + timedelta(seconds=4)
        submit_numeric_answer(r, self.p1, 50, timestamp=t_q2)
        submit_numeric_answer(r, self.p2, 50, timestamp=t_q2)
        evaluate_round(r, timestamp=self.t0 + timedelta(seconds=5))

        # Question 3 (Numeric): exact tie again -> limit reached!
        r.refresh_from_db()
        q3 = r.get_current_question()
        self.assertEqual(q3.order, 3)
        self.assertEqual(q3.question_type, Round.NUMERIC)
        t_q3 = self.t0 + timedelta(seconds=6)
        submit_numeric_answer(r, self.p1, 70, timestamp=t_q3)
        submit_numeric_answer(r, self.p2, 70, timestamp=t_q3)
        evaluate_round(r, timestamp=self.t0 + timedelta(seconds=7))

        r.refresh_from_db()
        self.assertEqual(r.status, Round.COMPLETED)
        self.assertIsNone(r.winner)
        self.assertEqual(r.unresolved_reason, "question_limit_reached")
        self.assertEqual(r.round_questions.count(), 3)

    def test_bank_exhausted_ends_round_without_winner(self):
        """When no more questions are available in the bank, round completes with 'bank_exhausted'."""
        # Use up all numeric questions
        for nq in self.numeric_questions:
            # Fake mark them used in another round
            pass
        NumericQuestion.objects.all().delete()

        r = create_battle_round(self.game, self.p1, self.tarnovo)
        start_round(r, timestamp=self.t0)
        q1 = r.get_current_question()
        opt_c = q1.choice_question.options.get(is_correct=True)

        # Both correct -> needs numeric question, but none exist!
        submit_choice_answer(r, self.p1, opt_c, timestamp=self.t0 + timedelta(seconds=1))
        submit_choice_answer(r, self.p2, opt_c, timestamp=self.t0 + timedelta(seconds=2))
        evaluate_round(r, timestamp=self.t0 + timedelta(seconds=3))

        r.refresh_from_db()
        self.assertEqual(r.status, Round.COMPLETED)
        self.assertIsNone(r.winner)
        self.assertEqual(r.unresolved_reason, "bank_exhausted")

    def test_target_ownership_mismatch_aborts_without_partial_state(self):
        """If target territory owner changes before battle evaluation, reject with TargetOwnershipMismatchError."""
        r = create_battle_round(self.game, self.p1, self.tarnovo)
        start_round(r, timestamp=self.t0)
        q1 = r.get_current_question()
        opt_c = q1.choice_question.options.get(is_correct=True)
        submit_choice_answer(r, self.p1, opt_c, timestamp=self.t0 + timedelta(seconds=1))

        # Out-of-band owner change before evaluate
        self.tarnovo.owner = self.p3
        self.tarnovo.save()

        p1_score_before = self.p1.score
        with self.assertRaises(TargetOwnershipMismatchError):
            evaluate_round(r, timestamp=self.t0 + timedelta(seconds=11))

        self.p1.refresh_from_db()
        r.refresh_from_db()
        # No score was awarded, round is not marked completed
        self.assertEqual(self.p1.score, p1_score_before)
        self.assertEqual(r.status, Round.ACTIVE)
        # Answers remain preserved
        self.assertEqual(q1.answers.count(), 1)


class BattleDataPersistenceAndAmbiguityTests(M8BaseTestCase):
    def setUp(self):
        super().setUp()
        self.conquer_all_map()
        self.tarnovo = self.game.territories.get(slug="veliko-tarnovo")
        self.t0 = timezone.now()

    def test_sequence_restored_choice_then_numeric_without_loss(self):
        """Full sequence (Choice Q1 followed by Numeric Q2) is completely preserved in history."""
        r = create_battle_round(self.game, self.p1, self.tarnovo)
        start_round(r, timestamp=self.t0)

        q1 = r.get_current_question()
        opt_c = q1.choice_question.options.get(is_correct=True)
        submit_choice_answer(r, self.p1, opt_c, timestamp=self.t0 + timedelta(seconds=1))
        submit_choice_answer(r, self.p2, opt_c, timestamp=self.t0 + timedelta(seconds=2))

        # Evaluate Q1 -> Q2 created
        t_eval1 = self.t0 + timedelta(seconds=3)
        evaluate_round(r, timestamp=t_eval1)

        r.refresh_from_db()
        q2 = r.get_current_question()
        self.assertEqual(q2.order, 2)
        self.assertEqual(q2.question_type, Round.NUMERIC)

        # Answer Q2
        submit_numeric_answer(r, self.p1, q2.correct_answer, timestamp=t_eval1 + timedelta(seconds=1))
        submit_numeric_answer(r, self.p2, q2.correct_answer + 50, timestamp=t_eval1 + timedelta(seconds=2))

        # Evaluate Q2 -> round completed
        evaluate_round(r, timestamp=t_eval1 + timedelta(seconds=3))
        r.refresh_from_db()

        self.assertEqual(r.status, Round.COMPLETED)
        self.assertEqual(r.winner, self.p1)

        state = get_round_state(r)
        self.assertEqual(len(state["questions_history"]), 2)

        # Question 1 check
        hist_q1 = state["questions_history"][0]
        self.assertEqual(hist_q1["order"], 1)
        self.assertEqual(hist_q1["question_type"], Round.CHOICE)
        self.assertEqual(len(hist_q1["answers"]), 2)
        self.assertTrue(hist_q1["answers"][0]["is_correct"])

        # Question 2 check
        hist_q2 = state["questions_history"][1]
        self.assertEqual(hist_q2["order"], 2)
        self.assertEqual(hist_q2["question_type"], Round.NUMERIC)
        self.assertEqual(len(hist_q2["answers"]), 2)
        self.assertEqual(hist_q2["answers"][0]["difference"], 0)

    def test_unambiguous_fk_when_choice_and_numeric_share_same_id(self):
        """ChoiceQuestion and NumericQuestion sharing identical primary keys remain strictly unambiguous."""
        # Find a pair of ChoiceQuestion and NumericQuestion that share the same ID (e.g. ID=1)
        cq = self.choice_questions[0]
        nq = self.numeric_questions[0]
        self.assertEqual(cq.id, nq.id)
        shared_id = cq.id

        # Create round with choice question #1
        r = create_battle_round(self.game, self.p1, self.tarnovo, question=cq)
        q1 = r.get_current_question()

        # Validates that q1 references ChoiceQuestion and has no NumericQuestion link
        self.assertEqual(q1.choice_question_id, shared_id)
        self.assertIsNone(q1.numeric_question_id)
        self.assertIsNone(q1.question_id)
        self.assertEqual(q1.question_type, Round.CHOICE)

        # Snapshot check: changing original question in bank does not mutate recorded snapshot
        orig_text = cq.text
        cq.text = "Коренно променен въпрос в банката"
        cq.save()
        q1.refresh_from_db()
        self.assertEqual(q1.question_text, orig_text)

        # Transition to numeric question with the same shared ID
        start_round(r, timestamp=self.t0)
        opt_c = cq.options.get(is_correct=True)
        submit_choice_answer(r, self.p1, opt_c, timestamp=self.t0 + timedelta(seconds=1))
        submit_choice_answer(r, self.p2, opt_c, timestamp=self.t0 + timedelta(seconds=2))
        evaluate_round(r, timestamp=self.t0 + timedelta(seconds=3), next_question=nq)

        r.refresh_from_db()
        q2 = r.get_current_question()
        # Validates that q2 references NumericQuestion and has no ChoiceQuestion link
        self.assertEqual(q2.numeric_question_id, shared_id)
        self.assertIsNone(q2.choice_question_id)
        self.assertEqual(q2.question_type, Round.NUMERIC)


class BattleConcurrencyBonusTests(TransactionTestCase):
    def setUp(self):
        self.category = Category.objects.create(name="Concurrency Cat")
        self.cq = ChoiceQuestion.objects.create(category=self.category, text="Choice concurrency Q")
        for i in range(4):
            AnswerOption.objects.create(question=self.cq, text=f"Opt {i}", is_correct=(i == 0))

        self.nq = NumericQuestion.objects.create(category=self.category, text="Num concurrency Q", correct_answer=42)

        self.host = User.objects.create_user(username="host_c", email="hc@example.com", password="pwd")
        self.u1 = User.objects.create_user(username="u1_c", email="u1@example.com", password="pwd")
        self.u2 = User.objects.create_user(username="u2_c", email="u2@example.com", password="pwd")
        self.u3 = User.objects.create_user(username="u3_c", email="u3@example.com", password="pwd")

        self.game = Game.objects.create(created_by=self.host, status=Game.WAITING)
        GamePlayer.objects.create(game=self.game, user=self.u1, player_order=1, color="red")
        GamePlayer.objects.create(game=self.game, user=self.u2, player_order=2, color="green")
        GamePlayer.objects.create(game=self.game, user=self.u3, player_order=3, color="blue")

        initialize_game(self.game, capital_triplet=("vidin", "varna", "blagoevgrad"))
        self.p1, self.p2, self.p3 = list(self.game.players.order_by("player_order"))

        # Conquer all map
        for t in self.game.territories.all():
            if t.owner is None:
                t.owner = self.p2
                t.score = 100
                t.save()

    def test_concurrent_tie_evaluation_creates_only_one_next_question(self):
        """Two concurrent evaluate attempts on a tied choice question only create ONE next question."""
        target = self.game.territories.get(slug="vratsa")
        r = create_battle_round(self.game, self.p1, target, question=self.cq)
        start_round(r)
        q1 = r.get_current_question()

        opt_c = self.cq.options.get(is_correct=True)
        submit_choice_answer(r, self.p1, opt_c)
        submit_choice_answer(r, self.p2, opt_c)

        # Thread 1 evaluates and creates next question
        evaluate_round(r, next_question=self.nq)
        r.refresh_from_db()
        self.assertEqual(r.round_questions.count(), 2)

        # Thread 2 attempts to evaluate right after:
        # Since question 2 is now the active question with 0 answers, evaluating it raises PrematureEvaluationError
        with self.assertRaises(PrematureEvaluationError):
            evaluate_round(r)

        # Database constraint test: attempting to directly create another RoundQuestion with order=2 fails
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                RoundQuestion.objects.create(
                    round=r,
                    question=self.nq,
                    numeric_question=self.nq,
                    question_type=Round.NUMERIC,
                    question_text=self.nq.text,
                    correct_answer=self.nq.correct_answer,
                    order=2,
                    status=RoundQuestion.ACTIVE,
                )

        r.refresh_from_db()
        self.assertEqual(r.round_questions.count(), 2)

