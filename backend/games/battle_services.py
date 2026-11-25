import random
from datetime import timedelta
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.utils import timezone

from questions.models import AnswerOption, ChoiceQuestion, NumericQuestion
from .capture_services import (
    CAPTURE_REWARD,
    TERRITORY_SCORE_INCREMENT,
    WIN_REWARD,
    TerritoryNotAdjacentError,
)
from .models import (
    Capital,
    Game,
    GamePlayer,
    Round,
    RoundAnswer,
    RoundQuestion,
    RoundRanking,
    Territory,
    TerritoryCapture,
    TerritorySelectionRight,
)
from .round_services import (
    AnswerDeadlineExpiredError,
    DuplicateAnswerError,
    InvalidAnswerValueError,
    InvalidGameStateError,
    InvalidRoundStateError,
    NoQuestionsAvailableError,
    PlayerNotEligibleError,
    PlayerNotFoundError,
    PrematureEvaluationError,
    RoundAlreadyCompletedError,
    RoundNotFoundError,
    RoundServiceError,
    UnfinishedRoundExistsError,
    _resolve_game,
    _resolve_player,
    _resolve_round,
)


class BattleServiceError(RoundServiceError):
    """Base exception for battle service layer operations."""
    pass


class MapNotFullyConqueredError(BattleServiceError):
    """Raised when attempting to create a battle before all territories on the map are owned."""
    pass


class TargetTerritoryNotEligibleError(BattleServiceError):
    """Raised when the target territory is free, belongs to attacker, or belongs to another game."""
    pass


class DefenderMismatchError(BattleServiceError):
    """Raised when caller specifies a defender that does not own the target territory."""
    pass


class InvalidAnswerOptionError(BattleServiceError):
    """Raised when selected option does not belong to the current choice question."""
    pass


class TargetOwnershipMismatchError(BattleServiceError):
    """Raised when the target territory owner has changed before battle resolution."""
    pass


def _resolve_territory(territory_or_id):
    if isinstance(territory_or_id, Territory):
        if territory_or_id.pk:
            territory_or_id.refresh_from_db()
        return territory_or_id
    try:
        return Territory.objects.select_related("game", "owner").get(pk=int(territory_or_id))
    except (Territory.DoesNotExist, ValueError, TypeError):
        raise TargetTerritoryNotEligibleError(f"Territory '{territory_or_id}' does not exist.")


def _resolve_option(option_or_id):
    if isinstance(option_or_id, AnswerOption):
        return option_or_id
    try:
        return AnswerOption.objects.select_related("question").get(pk=int(option_or_id))
    except (AnswerOption.DoesNotExist, ValueError, TypeError):
        raise InvalidAnswerOptionError(f"Answer option '{option_or_id}' does not exist.")


def get_eligible_attack_targets(game_or_id, attacker_or_id):
    """
    Returns a QuerySet of enemy territories that the attacker is eligible to attack:
    - Belongs to the same game
    - Owned by another player (not free, not owned by attacker)
    - Adjacent to at least one territory owned by the attacker (including capital).
    """
    game = _resolve_game(game_or_id)
    attacker = _resolve_player(attacker_or_id)

    attacker_territory_ids = list(
        Territory.objects.filter(game=game, owner=attacker).values_list("id", flat=True)
    )
    if not attacker_territory_ids:
        return Territory.objects.none()

    return (
        Territory.objects.filter(game=game)
        .exclude(owner=attacker)
        .filter(owner__isnull=False)
        .filter(neighbors__id__in=attacker_territory_ids)
        .distinct()
    )


def create_battle_round(
    game_or_id,
    attacker_or_id,
    territory_or_id,
    *,
    defender_or_id=None,
    question=None,
    seed=None,
):
    """
    Creates a new battle round in 'pending' status:
    - Precondition: game is active.
    - Precondition: all territories on the map are conquered (no free territories).
    - Precondition: no unfinished rounds and no pending selection rights in this game.
    - Attacker must belong to the game.
    - Target territory must belong to the same game, have an owner, and not belong to attacker.
    - Target territory must be adjacent to at least one territory owned by attacker.
    - Defender is determined by target_territory.owner (rejects mismatched defender).
    - If target has a Capital: round_type is 'capital_attack'; otherwise 'battle'.
    - Selects a random unused ChoiceQuestion with 4 options and 1 correct answer.
    - Snapshots initial ChoiceQuestion as RoundQuestion (order 1).
    - Targets attacker and defender for place [1].
    - All executed atomically.
    """
    game = _resolve_game(game_or_id)
    attacker = _resolve_player(attacker_or_id)
    target = _resolve_territory(territory_or_id)

    with transaction.atomic():
        game = Game.objects.select_for_update().get(pk=game.pk)
        attacker = GamePlayer.objects.select_for_update().get(pk=attacker.pk)
        target = Territory.objects.select_for_update().get(pk=target.pk)

        if game.status != Game.ACTIVE:
            raise InvalidGameStateError(
                f"Game #{game.id} is in status '{game.status}'. Battles can only be created for active games."
            )

        if attacker.game_id != game.id:
            raise PlayerNotEligibleError(
                f"Attacker '{attacker.user.username}' does not belong to Game #{game.id}."
            )

        # Check full conquest
        free_count = game.territories.filter(owner__isnull=True).count()
        if free_count > 0:
            raise MapNotFullyConqueredError(
                f"Map is not fully conquered ({free_count} free territories remain). Battle phase requires a full map."
            )

        # Check unfinished rounds
        unfinished = game.rounds.filter(status__in=[Round.PENDING, Round.ACTIVE, Round.OPEN]).exists()
        if unfinished:
            raise UnfinishedRoundExistsError(
                f"Game #{game.id} already has an unfinished round. Only one unfinished round is permitted at a time."
            )

        # Check pending selection rights
        pending_rights = TerritorySelectionRight.objects.filter(
            round__game=game,
            used_choices__lt=models.F("allocated_choices"),
        ).exists()
        if pending_rights:
            from .capture_services import PendingSelectionRightsError
            raise PendingSelectionRightsError("Cannot create battle while unexercised selection rights remain.")

        # Target validation
        if target.game_id != game.id:
            raise TargetTerritoryNotEligibleError("Target territory belongs to a different game.")

        if target.owner is None:
            raise TargetTerritoryNotEligibleError("Cannot attack a free territory in battle phase.")

        if target.owner_id == attacker.id:
            raise TargetTerritoryNotEligibleError("Cannot attack your own territory.")

        # Defender resolution
        defender = target.owner
        if defender_or_id is not None:
            provided_defender = _resolve_player(defender_or_id)
            if provided_defender.id != defender.id:
                raise DefenderMismatchError(
                    f"Provided defender '{provided_defender.user.username}' does not match "
                    f"target territory owner '{defender.user.username}'."
                )

        # Adjacency check: target must border at least one territory owned by attacker
        attacker_territories = game.territories.filter(owner=attacker)
        is_adjacent = target.neighbors.filter(id__in=attacker_territories.values_list("id", flat=True)).exists()
        if not is_adjacent:
            raise TerritoryNotAdjacentError(
                f"Target territory '{target.name}' is not adjacent to any territory owned by attacker "
                f"'{attacker.user.username}'."
            )

        # Determine battle vs capital attack
        is_capital = Capital.objects.filter(territory=target).exists()
        round_type = Round.CAPITAL_ATTACK if is_capital else Round.BATTLE

        # Select unused ChoiceQuestion
        used_choice_ids = set(
            RoundQuestion.objects.filter(round__game=game, choice_question__isnull=False).values_list(
                "choice_question_id", flat=True
            )
        )
        used_choice_ids.update(
            Round.objects.filter(game=game, choice_question__isnull=False).values_list(
                "choice_question_id", flat=True
            )
        )

        if question is not None:
            if not isinstance(question, ChoiceQuestion):
                raise InvalidAnswerValueError("Provided question must be an instance of ChoiceQuestion.")
            if question.id in used_choice_ids:
                raise NoQuestionsAvailableError(f"Choice question #{question.id} already used in this game.")
            if question.options.count() != 4 or question.options.filter(is_correct=True).count() != 1:
                raise InvalidAnswerValueError("Choice question must have exactly 4 options and exactly 1 correct.")
            chosen_q = question
        else:
            candidates = list(
                ChoiceQuestion.objects.exclude(id__in=used_choice_ids)
                .prefetch_related("options")
                .order_by("id")
            )
            valid_candidates = [
                q
                for q in candidates
                if q.options.count() == 4 and sum(1 for o in q.options.all() if o.is_correct) == 1
            ]
            if not valid_candidates:
                raise NoQuestionsAvailableError("No unused valid choice questions available in question bank.")
            rng = random.Random(seed) if seed is not None else random
            chosen_q = rng.choice(valid_candidates)

        correct_opt = chosen_q.options.get(is_correct=True)

        max_num = game.rounds.aggregate(models.Max("number"))["number__max"] or 0
        round_number = max_num + 1

        round_obj = Round.objects.create(
            game=game,
            number=round_number,
            status=Round.PENDING,
            round_type=round_type,
            question_type=Round.CHOICE,
            choice_question=chosen_q,
            target_territory=target,
            attacker=attacker,
            defender=defender,
        )

        initial_rq = RoundQuestion.objects.create(
            round=round_obj,
            choice_question=chosen_q,
            question_type=Round.CHOICE,
            question_text=chosen_q.text,
            correct_option=correct_opt,
            correct_answer=None,
            order=1,
            status=RoundQuestion.PENDING,
            target_places="1",
        )
        initial_rq.target_players.set([attacker, defender])

        return round_obj


def submit_choice_answer(round_or_id, player_or_id, option_or_id, *, timestamp=None):
    """
    Submits a choice answer for the active ChoiceQuestion in the round:
    - Validates game and round are active.
    - Validates player belongs to game and is one of the target players.
    - Validates current question is a ChoiceQuestion.
    - Validates option belongs to the current choice question.
    - Uses application trusted time before checking deadline.
    - Rejects if timestamp >= deadline.
    - Rejects duplicate answers for this question.
    - Records RoundAnswer with is_correct flag.
    """
    round_obj = _resolve_round(round_or_id)
    player = _resolve_player(player_or_id)
    option = _resolve_option(option_or_id)

    trusted_time = timestamp if timestamp is not None else timezone.now()

    with transaction.atomic():
        round_obj = Round.objects.select_for_update().get(pk=round_obj.pk)

        if round_obj.game.status != Game.ACTIVE:
            raise InvalidGameStateError("Game is not active.")

        if round_obj.status == Round.COMPLETED:
            raise RoundAlreadyCompletedError("Cannot submit answer to a completed round.")

        if round_obj.status != Round.ACTIVE:
            raise InvalidRoundStateError(
                f"Round #{round_obj.id} is in status '{round_obj.status}'. Only active rounds accept answers."
            )

        current_q = round_obj.get_current_question()
        if not current_q or current_q.status != RoundQuestion.ACTIVE:
            raise InvalidRoundStateError("No active question currently accepting answers in this round.")

        if current_q.question_type != Round.CHOICE:
            raise InvalidRoundStateError(
                f"Current question #{current_q.order} is of type '{current_q.question_type}', not 'choice'."
            )

        if player.game_id != round_obj.game_id:
            raise PlayerNotEligibleError(
                f"Player #{player.id} belongs to Game #{player.game_id}, not Game #{round_obj.game_id}."
            )

        if not current_q.target_players.filter(pk=player.pk).exists():
            raise PlayerNotEligibleError(
                f"Player '{player.user.username}' is not eligible to answer Question #{current_q.order}."
            )

        # Validate that option belongs to the current question
        if option.question_id != current_q.choice_question_id:
            raise InvalidAnswerOptionError(
                f"Selected option #{option.id} ('{option.text}') belongs to ChoiceQuestion #{option.question_id}, "
                f"not the active question #{current_q.choice_question_id}."
            )

        # Deadline check
        if trusted_time >= current_q.deadline:
            raise AnswerDeadlineExpiredError(
                f"Answer submitted at {trusted_time.isoformat()} is at or after deadline {current_q.deadline.isoformat()}."
            )

        # Duplicate answer check
        if RoundAnswer.objects.filter(round_question=current_q, player=player).exists():
            raise DuplicateAnswerError(
                f"Player '{player.user.username}' has already submitted an answer for Question #{current_q.order}."
            )

        answer = RoundAnswer.objects.create(
            round=round_obj,
            round_question=current_q,
            player=player,
            selected_option=option,
            is_correct=option.is_correct,
            submitted_at=trusted_time,
        )

        return answer


def _finalize_battle_consequences(round_obj, winner, trusted_time, unresolved_reason=""):
    """
    Applies battle / capital_attack consequences atomically:
    - Verifies target territory owner still matches round_obj.defender.
    - If battle:
        - Attacker wins: target owner becomes attacker, score += 100, attacker score += 300 (200 win + 100 capture), logs TerritoryCapture.
        - Defender wins: target owner and score unchanged, defender score += 200.
    - If capital_attack:
        - Winner gets +200 points. Capital owner, health, and territory score remain unchanged.
    - If no winner:
        - No territory changes, no score increments.
    - Sets round status = completed, winner, completed_at, unresolved_reason.
    """
    target = round_obj.target_territory
    if target:
        target.refresh_from_db()
        if target.owner_id != round_obj.defender_id:
            raise TargetOwnershipMismatchError(
                f"Target territory '{target.name}' is no longer owned by defender "
                f"'{round_obj.defender.user.username}' (current owner: "
                f"'{target.owner.user.username if target.owner else 'None'}')."
            )

    if winner:
        if round_obj.round_type == Round.BATTLE:
            if winner.id == round_obj.attacker_id:
                score_before = target.score
                target.owner = round_obj.attacker
                target.score += TERRITORY_SCORE_INCREMENT
                target.save(update_fields=["owner", "score"])

                round_obj.attacker.score += WIN_REWARD + CAPTURE_REWARD
                round_obj.attacker.save(update_fields=["score"])

                TerritoryCapture.objects.create(
                    round=round_obj,
                    player=round_obj.attacker,
                    territory=target,
                    choice_number=1,
                    points_awarded=CAPTURE_REWARD,
                    territory_score_before=score_before,
                    territory_score_after=target.score,
                )
            elif winner.id == round_obj.defender_id:
                round_obj.defender.score += WIN_REWARD
                round_obj.defender.save(update_fields=["score"])
        elif round_obj.round_type == Round.CAPITAL_ATTACK:
            # Capital attack: winner gets win reward (+200); capital health, owner, score unchanged
            winner.score += WIN_REWARD
            winner.save(update_fields=["score"])

    round_obj.status = Round.COMPLETED
    round_obj.completed_at = trusted_time
    round_obj.winner = winner
    round_obj.unresolved_reason = unresolved_reason
    round_obj.save()

    return round_obj

