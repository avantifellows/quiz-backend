import asyncio
from fastapi import APIRouter, status, HTTPException, Query
import random
from copy import deepcopy
from fastapi.responses import JSONResponse
from fastapi.encoders import jsonable_encoder
import pymongo
from database import get_quiz_db
from schemas import EventType, QuizType
from models import (
    Event,
    Session,
    SessionAnswer,
    SessionResponse,
    UpdateSession,
    UpdateSessionResponse,
)
from datetime import datetime
from logger_config import get_logger
from typing import Any, Dict, List, Optional
from settings import Settings
from services.scoring import compute_session_metrics
from services.form_visibility import (
    answer_option_indices,
    compute_form_question_visibility,
)
from cache import get_cached_quiz, cache_get, cache_set, cache_key
from services.session_answer_updates import (
    validate_answer_updates_before_read,
    validate_answer_update_bounds,
    build_answer_update_set,
    session_answers_meta_projection,
)


def str_to_datetime(value) -> Optional[datetime]:
    """
    Convert a datetime-like value to python datetime.
    - Accepts ISO strings (common via jsonable_encoder) or BSON datetimes from Mongo.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(value)


def _is_conditional_form(quiz) -> bool:
    """A form with at least one display_condition (conditional follow-up question)."""
    if (quiz.get("metadata") or {}).get("quiz_type") != QuizType.form.value:
        return False
    return any(
        question.get("display_condition") is not None
        for question_set in quiz.get("question_sets") or []
        for question in question_set.get("questions") or []
    )


def shuffle_question_order(quiz, shuffle=False):
    """returns shuffled question order for a quiz if shuffle is True, else returns sequential order"""
    # A conditional form is never shuffled, whatever its shuffle flag: a follow-up must stay
    # below its trigger.
    if _is_conditional_form(quiz):
        shuffle = False
    question_sets = quiz["question_sets"]
    question_order = []
    bucket_size = Settings().subset_size

    global_index = 0  # Track global index across all questions
    # Iterate over each question set
    for question_set in question_sets:
        total_questions = len(
            question_set["questions"]
        )  # Get total number of questions in the current set
        num_blocks = (
            total_questions + bucket_size - 1
        ) // bucket_size  # Equivalent to Math.ceil(total_questions / subset_size)

        # For each block (subset of questions)
        for block in range(num_blocks):
            # Get the start and end index for the current block
            start = block * bucket_size
            end = min(start + bucket_size, total_questions)
            block_indices = list(range(global_index, global_index + (end - start)))

            # Shuffle the current block using Fisher-Yates algorithm
            if shuffle is True:
                # Shuffle the block indices
                random.shuffle(block_indices)

            # Append the shuffled indices to question_order
            question_order.extend(block_indices)

            # Update global index for the next set of questions
            global_index += len(block_indices)
    return question_order


router = APIRouter(prefix="/sessions", tags=["Sessions"])
logger = get_logger()


def _is_required_form_answer_complete(question: Dict[str, Any], answer: Any) -> bool:
    if answer is None:
        return False

    question_type = question.get("type")
    if question_type == "subjective":
        return isinstance(answer, str) and answer.strip() != ""

    if question_type in ["numerical-integer", "numerical-float"]:
        return isinstance(answer, (int, float))

    if question_type == "single-choice-other":
        selected = answer_option_indices(answer, question_type)
        if not selected:
            return False
        # the LAST option is "Other": choosing it requires the free text to be filled
        other_index = len(question.get("options") or []) - 1
        if other_index >= 0 and other_index in selected:
            other_text = answer.get("other_text")
            return isinstance(other_text, str) and other_text.strip() != ""
        return True

    if question_type in ["matrix-rating", "matrix-numerical", "matrix-subjective"]:
        if not isinstance(answer, dict):
            return False
        matrix_rows = question.get("matrix_rows") or []
        if len(matrix_rows) == 0:
            return False
        # blank row labels are stored under the "__default__" key by the
        # frontend answer entry components (e.g. single-row matrix ratings)
        row_values = [
            answer[row]
            if row in answer
            else (answer.get("__default__") if not str(row or "").strip() else None)
            for row in matrix_rows
        ]
        if question_type in ["matrix-subjective", "matrix-numerical"]:
            return all(
                isinstance(value, str) and value.strip() != "" for value in row_values
            )
        return all(isinstance(value, int) for value in row_values)

    return isinstance(answer, list) and len(answer) > 0


async def _hydrate_required_form_question_details(db, quiz: Dict[str, Any]) -> None:
    """Load full question docs for a question set when the required-answer check needs
    fields the quiz doc trims from beyond-subset questions: `matrix_rows` for matrix
    types, `options` for single-choice-other (to know which option is "Other")."""
    for question_set_index, question_set in enumerate(quiz.get("question_sets") or []):
        questions = question_set.get("questions") or []
        has_missing_details = any(
            (
                question.get("type")
                in ["matrix-rating", "matrix-numerical", "matrix-subjective"]
                and not question.get("matrix_rows")
            )
            or (
                question.get("type") == "single-choice-other"
                and not question.get("options")
            )
            for question in questions
        )
        if has_missing_details:
            quiz["question_sets"][question_set_index]["questions"] = (
                await db.questions.find({"question_set_id": question_set["_id"]})
                .sort("_id", 1)
                .to_list(length=None)
            )


def _get_incomplete_required_form_positions(
    quiz: Dict[str, Any], session: Dict[str, Any]
) -> List[int]:
    positions = []
    session_answers = session.get("session_answers") or []
    flat_questions = [
        question
        for question_set in quiz.get("question_sets") or []
        for question in question_set.get("questions") or []
    ]
    visibility = compute_form_question_visibility(flat_questions, session_answers)
    for position, question in enumerate(flat_questions):
        # A hidden question is never required — its answer legitimately stays null, so
        # skip it. Without this a form with any conditional question could never be
        # submitted under require_all_questions.
        if not visibility[position]:
            continue
        # required=False marks a per-question opt-out from require_all_questions
        if question.get("required") is False:
            continue
        answer = (
            session_answers[position].get("answer")
            if position < len(session_answers)
            else None
        )
        if not _is_required_form_answer_complete(question, answer):
            positions.append(position)
    return positions


def _time_elapsed_secs(dt_1, dt_2) -> float:
    d1 = str_to_datetime(dt_1)
    d2 = str_to_datetime(dt_2)
    if d1 is None or d2 is None:
        return 0
    return (d1 - d2).total_seconds()


def derive_time_remaining(time_limit_max: int, total_time_spent: int) -> int:
    """Clamp to avoid negative time_remaining due to polling/latency gaps."""
    return max(0, int(time_limit_max) - int(total_time_spent))


def _is_answer_submitted(answer) -> bool:
    """Used to gate homework reveal endpoint: allow only after submit."""
    if answer is None:
        return False
    if isinstance(answer, str):
        return answer.strip() != ""
    if isinstance(answer, list):
        return len(answer) > 0
    if isinstance(answer, dict):
        return len(answer) > 0
    # numbers/bools
    return True


@router.get("/preflight")
async def quiz_preflight(
    quiz_id: str = Query(...),
    user_id: str = Query(...),
):
    """
    Lightweight helper endpoint for FE.
    Returns whether FE should request quiz with answers included.
    """
    db = get_quiz_db()
    # Only the end flag is used, so fetch only that field (about 60 bytes instead of the
    # whole ~24 KB session).
    latest_session = await db.sessions.find_one(
        {"quiz_id": quiz_id, "user_id": user_id},
        {"_id": 0, "has_quiz_ended": 1},
        sort=[("_id", pymongo.DESCENDING)],
    )

    has_quiz_ended = bool(
        latest_session and latest_session.get("has_quiz_ended") is True
    )
    # Product decision: preflight is based only on session end state.
    include_answers = has_quiz_ended

    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content=jsonable_encoder(
            {
                "include_answers": include_answers,
            }
        ),
    )


@router.post("/", response_model=SessionResponse)
async def create_session(session: Session):
    logger.info(
        f"Creating new session for user: {session.user_id} and quiz: {session.quiz_id}"
    )
    current_session = jsonable_encoder(session)
    db = get_quiz_db()

    quiz = await get_cached_quiz(current_session["quiz_id"])

    if quiz is None:
        error_message = (
            f"Quiz {current_session['quiz_id']} not found while creating the session"
        )
        logger.error(error_message)
        raise HTTPException(
            status_code=404,
            detail=error_message,
        )

    # try to get the previous two sessions of a user+quiz pair if they exist
    # The latest session is needed in full (it is returned or cloned). Of the one before it,
    # only the number of events is used, so it comes back as {"events": <count-sized list>}
    # instead of a full ~24 KB document. One round trip, as before.
    facet_cursor = await db.sessions.aggregate(
        [
            {
                "$match": {
                    "quiz_id": current_session["quiz_id"],
                    "user_id": current_session["user_id"],
                }
            },
            {"$sort": {"_id": pymongo.DESCENDING}},
            {"$limit": 2},
            {
                "$facet": {
                    "last": [{"$limit": 1}],
                    "second_last": [
                        {"$skip": 1},
                        {
                            "$project": {
                                "_id": 1,
                                "events_count": {
                                    "$cond": [
                                        {"$isArray": "$events"},
                                        {"$size": "$events"},
                                        None,
                                    ]
                                },
                            }
                        },
                    ],
                }
            },
        ]
    )
    facet_rows = await facet_cursor.to_list(length=None)
    previous_two_sessions = []
    if facet_rows:
        previous_two_sessions.extend(facet_rows[0]["last"])
        for row in facet_rows[0]["second_last"]:
            # Only len(second_last_session["events"]) is read below; keep that contract
            # without shipping the events themselves. A missing/non-array events field
            # becomes a missing key, as before.
            stub = {"_id": row["_id"]}
            if row.get("events_count") is not None:
                stub["events"] = [None] * row["events_count"]
            previous_two_sessions.append(stub)
    last_session, second_last_session = None, None
    # only one session exists
    if len(previous_two_sessions) == 1:
        logger.info("Only one previous session exists for this user-quiz combo")
        last_session = previous_two_sessions[0]
    # two previous sessions exist
    elif len(previous_two_sessions) == 2:
        logger.info("Two previous sessions exists for this user-quiz combo")
        last_session, second_last_session = previous_two_sessions  # unpack

    session_answers = []
    if last_session is None:
        logger.info("No previous session exists for this user-quiz combo")
        current_session["is_first"] = True
        if session.omr_mode:
            current_session["question_order"] = shuffle_question_order(
                quiz, shuffle=False
            )
        else:
            current_session["question_order"] = shuffle_question_order(
                quiz, shuffle=quiz["shuffle"]
            )
        if quiz["time_limit"] is not None:
            current_session["time_limit_max"] = quiz["time_limit"]["max"]

        if "question_sets" in quiz and quiz["question_sets"]:
            for question_set_index, question_set in enumerate(quiz["question_sets"]):
                for question_index, question in enumerate(question_set["questions"]):
                    session_answers.append(
                        jsonable_encoder(
                            SessionAnswer.model_validate(
                                {"question_id": question["_id"]}
                            )
                        )
                    )
    else:
        condition_to_return_last_session = (
            # checking "events" key for backward compatibility
            "events" in last_session
            and (
                # no event has occurred in any session (quiz has not started)
                len(last_session["events"]) == 0
                or (
                    # ensure second_last_session is there and
                    # no event occurred in last session (as compared to second_last_session
                    second_last_session is not None
                    and len(last_session["events"])
                    == len(second_last_session["events"])
                )
            )
        )

        if condition_to_return_last_session is True:
            logger.info(
                f"No meaningful event has occurred in last_session. Returning this session which has id {last_session['_id']}"
            )
            if (
                last_session.get("has_quiz_ended")
                and last_session.get("metrics") is None
            ):
                session_metrics = compute_session_metrics(last_session, quiz)
                now = datetime.utcnow()
                update_result = await db.sessions.update_one(
                    {"_id": last_session["_id"]},
                    {"$set": {"metrics": session_metrics, "updated_at": now}},
                )
                if update_result.acknowledged:
                    last_session["metrics"] = session_metrics
                    last_session["updated_at"] = now
            # copy the omr mode value if changed (changes when toggled in UI)
            if (
                "omr_mode" not in last_session
                or last_session["omr_mode"] != session.omr_mode
            ):
                now = datetime.utcnow()
                last_session["omr_mode"] = session.omr_mode
                last_session["updated_at"] = now
                logger.info("Updating omr_mode value in last_session")
                update_result = await db.sessions.update_one(
                    {"_id": last_session["_id"]},
                    {"$set": {"omr_mode": session.omr_mode, "updated_at": now}},
                )
                if not update_result.acknowledged:
                    logger.error("Failed to update last session's omr_mode value")
                    raise HTTPException(
                        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                        detail="Failed to update last session's omr_mode value",
                    )

            return JSONResponse(
                status_code=status.HTTP_201_CREATED,
                content=jsonable_encoder(last_session),
            )

        # we reach here because some meaningful event (start/resume/end) has occurred in last_session
        # so, we HAVE to distinguish between current_session and last_session by creating
        # a new session for current_session
        logger.info(
            f"Some meaningful event has occurred in last_session, creating new session for user: {session.user_id} and quiz: {session.quiz_id} with {session.omr_mode} as omr_mode"
        )
        if not isinstance(last_session.get("question_order"), list) or not isinstance(
            last_session.get("session_answers"), list
        ):
            error_message = (
                f"Previous session {last_session['_id']} has invalid question data"
            )
            logger.error(error_message)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=error_message,
            )

        current_session["is_first"] = False
        current_session["events"] = last_session.get("events", [])
        current_session["time_remaining"] = last_session.get("time_remaining", None)
        current_session["has_quiz_ended"] = last_session.get("has_quiz_ended", False)
        current_session["metrics"] = last_session.get("metrics", None)
        current_session["question_order"] = last_session["question_order"]
        current_session["time_limit_max"] = last_session.get("time_limit_max", None)
        # Keep precomputed timing fields consistent with copied events.
        current_session["start_quiz_time"] = last_session.get("start_quiz_time", None)
        current_session["end_quiz_time"] = last_session.get("end_quiz_time", None)
        current_session["total_time_spent"] = last_session.get("total_time_spent", None)

        # restore the answers from the last (previous) sessions
        session_answers_of_the_last_session = last_session["session_answers"]

        for _, session_answer in enumerate(session_answers_of_the_last_session):
            # note: we retain created_at key in session_answer
            for key in ["_id", "session_id"]:
                if key in session_answer:
                    session_answer.pop(key)

            # append with new session_answer "_id" keys
            session_answers.append(
                jsonable_encoder(SessionAnswer.model_validate(session_answer))
            )

    current_session["session_answers"] = session_answers

    # Derive time_remaining from time_limit_max and total_time_spent (if known).
    if current_session.get("time_limit_max") is not None:
        base_spent = current_session.get("total_time_spent")
        if base_spent is not None:
            current_session["time_remaining"] = derive_time_remaining(
                current_session["time_limit_max"], base_spent
            )
        elif current_session.get("time_remaining") is None:
            current_session["time_remaining"] = current_session["time_limit_max"]

    # Ensure updated_at is present and reflects the insert time
    current_session["updated_at"] = datetime.utcnow()

    # insert current session into db
    result = await db.sessions.insert_one(current_session)
    if result.acknowledged:
        logger.info(
            f"Created new session with id {result.inserted_id} for user: {session.user_id} and quiz: {session.quiz_id} with {session.omr_mode} as omr_mode"
        )
    else:
        logger.error(
            f"Failed to insert new session for user: {session.user_id} and quiz: {session.quiz_id} and omr_mode: {session.omr_mode}"
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to insert new session",
        )

    # return the created session (ensure datetimes/ObjectIds are JSON-safe)
    return JSONResponse(
        status_code=status.HTTP_201_CREATED, content=jsonable_encoder(current_session)
    )


class _EndQuizRaced(Exception):
    """An answer, visit or heartbeat write changed the session between end-quiz's read and
    its write, so the metrics computed from the read would not match the stored answers.
    """


_END_QUIZ_ATTEMPTS = 10


@router.patch("/{session_id}", response_model=UpdateSessionResponse)
async def update_session(session_id: str, session_updates: UpdateSession):
    # end-quiz scores the answers it read, then writes has_quiz_ended + metrics. Its write is
    # conditional on the answers and events being unchanged since that read; if another write
    # slipped in between, read and score again. Together with the conditional single-answer
    # write (which refuses writes once has_quiz_ended is set), an answer can no longer be stored
    # without being scored. After the last attempt it falls back to the old unconditional write.
    for attempt in range(_END_QUIZ_ATTEMPTS):
        try:
            return await _update_session_once(
                session_id, session_updates, guard_end=attempt < _END_QUIZ_ATTEMPTS - 1
            )
        except _EndQuizRaced:
            logger.warning(
                f"end-quiz for session {session_id} raced another write; re-reading and re-scoring (attempt {attempt + 1})"
            )
            # let the in-flight writes land before reading again
            await asyncio.sleep(0.005 * (attempt + 1))


async def _update_session_once(
    session_id: str, session_updates: UpdateSession, guard_end: bool
):
    """
    session is updated whenever
    * start button is clicked (start-quiz event)
    * resume button is clicked (resume-quiz event)
    * end button is clicked (end-quiz event)
    * dummy event logic added for JNV -- will be removed!

    when end-quiz event is sent, backend computes and stores metrics
    """
    new_event = jsonable_encoder(session_updates)["event"]
    log_message = f"Updating session with id {session_id} and event {new_event}"
    session_update_query = {}
    db = get_quiz_db()

    # answer_updates may not ride along with end-quiz. Scoring (compute_session_metrics) runs
    # on the in-memory session, while the fold only touches the update query — so an answer sent
    # with end-quiz would be persisted but scored as skipped, permanently. The frontend only
    # ever sends answer_updates with dummy/heartbeat events, so reject the combination outright
    # rather than making the scoring path depend on fold ordering.
    if new_event == EventType.end_quiz and session_updates.answer_updates:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="answer_updates cannot be combined with an end-quiz event",
        )

    if session_updates.answer_updates:
        try:
            validate_answer_updates_before_read(session_updates.answer_updates)
        except HTTPException as exc:
            logger.error(f"{exc.detail} (session: {session_id})")
            raise

    # Read only what this event needs.
    # - end-quiz scores the attempt, so it needs the full session (all session_answers).
    # - dummy/start/resume only need the timing fields, so we skip the (~33 KB) answers
    #   array via a lightweight projection. num_answers is kept so any folded answer_updates
    #   can be position-validated without loading the array.
    read_snapshot = None
    if new_event == EventType.end_quiz:
        session = await db.sessions.find_one({"_id": session_id})
        if session is not None:
            # the events list is mutated below; keep what was read for the guarded write
            read_snapshot = {
                "session_answers": deepcopy(session.get("session_answers")),
                "events": deepcopy(session.get("events")),
            }
    else:
        projection_pipeline = [
            {"$match": {"_id": session_id}},
            {
                "$project": {
                    "_id": 0,
                    "user_id": 1,
                    "quiz_id": 1,
                    "events": 1,
                    "total_time_spent": 1,
                    "start_quiz_time": 1,
                    "has_quiz_ended": 1,
                    "time_limit_max": 1,
                    **session_answers_meta_projection(),
                }
            },
        ]
        cursor = await db.sessions.aggregate(projection_pipeline)
        projection_result = await cursor.to_list(length=None)
        session = projection_result[0] if projection_result else None
    if session is None:
        logger.error(
            f"Received session update request, but session_id {session_id} not found"
        )
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"session {session_id} not found",
        )
    user_id, quiz_id = session["user_id"], session["quiz_id"]
    log_message += f", for user: {user_id} and quiz: {quiz_id}"
    logger.info(log_message)

    new_event_obj = jsonable_encoder(Event.model_validate({"event_type": new_event}))
    total_time_spent = session.get("total_time_spent", None)
    running_total = float(total_time_spent or 0)
    should_update_total_time_spent = total_time_spent is None
    has_started = session.get("start_quiz_time") is not None or (
        session.get("events")
        and session["events"][0].get("event_type") == EventType.start_quiz
    )
    if new_event == EventType.start_quiz:
        has_started = True
    has_ended = session.get("has_quiz_ended") is True

    gap_since_prev_event_end = 0.0
    if session["events"] is None:
        session["events"] = [new_event_obj]
        if "$set" not in session_update_query:
            session_update_query["$set"] = {"events": [new_event_obj]}
        else:
            session_update_query["$set"].update({"events": [new_event_obj]})
    else:
        last_event = session["events"][-1] if session.get("events") else None
        last_event_type = last_event.get("event_type") if last_event else None
        last_event_created_at = last_event.get("created_at") if last_event else None
        last_event_updated_at = last_event.get("updated_at") if last_event else None

        # Timing rules:
        # - Dummy events define active windows (count full duration).
        # - Resume events without a dummy in between get a capped gap (<= 20s).
        # - End always counts the final gap after the last event.
        if (
            new_event == EventType.dummy_event
            and last_event_type == EventType.dummy_event
        ):
            # We'll extend the previous dummy-event window by updating its updated_at.
            # We also use this to incrementally update session.total_time_spent without double-counting.
            prev_dummy_updated_at = last_event_updated_at
            # if previous event is dummy, just change the updated_at time of previous event
            last_event_index = len(session["events"]) - 1
            last_event_update_query = {
                "events."
                + str(last_event_index)
                + ".updated_at": new_event_obj["created_at"]
            }
            # mirror this update in-memory too (helps keep local state consistent)
            session["events"][-1]["updated_at"] = new_event_obj["created_at"]
            if "$set" not in session_update_query:
                session_update_query["$set"] = last_event_update_query
            else:
                session_update_query["$set"].update(last_event_update_query)

            # Increment total_time_spent by only the newly added dummy window extension:
            # new_updated_at - old_updated_at
            if has_started and not has_ended:
                delta = _time_elapsed_secs(
                    new_event_obj.get("created_at"), prev_dummy_updated_at
                )
                if delta > 0:
                    running_total += float(delta)
                    should_update_total_time_spent = True

        else:
            # Not a consecutive dummy; record the new event in the timeline.
            session["events"].append(new_event_obj)
            if "$push" not in session_update_query:
                session_update_query["$push"] = {"events": new_event_obj}
            else:
                session_update_query["$push"].update({"events": new_event_obj})

            # elapsed time since the previous event "ended" (updated_at if present, else created_at)
            gap_since_prev_event_end = _time_elapsed_secs(
                new_event_obj.get("created_at"),
                last_event_updated_at or last_event_created_at,
            )

            # If this is the first dummy-event after some non-dummy event, we can increment
            # total_time_spent by:
            # (dummy.created_at - prev_event.end) + (dummy.updated_at - dummy.created_at)
            if new_event == EventType.dummy_event:
                if has_started and not has_ended:
                    delta = gap_since_prev_event_end
                    delta += _time_elapsed_secs(
                        new_event_obj.get("updated_at"), new_event_obj.get("created_at")
                    )
                    if delta > 0:
                        running_total += float(delta)
                        should_update_total_time_spent = True
            elif new_event == EventType.end_quiz:
                # End-quiz always counts the final gap since the last event ended.
                if has_started and not has_ended and gap_since_prev_event_end > 0:
                    running_total += float(gap_since_prev_event_end)
                    should_update_total_time_spent = True
            elif new_event == EventType.resume_quiz:
                # Resume updates: if there was no dummy window in between, cap the gap at 20s.
                # - previous event is dummy: dummy already captured elapsed time, so add 0 here
                # - previous event is start/resume: add up to 20s to avoid counting long idle gaps
                if (
                    has_started
                    and not has_ended
                    and last_event_type != EventType.dummy_event
                ):
                    delta = max(0, min(gap_since_prev_event_end, 20))
                    if delta > 0:
                        running_total += float(delta)
                        should_update_total_time_spent = True

    # Precompute and store session-level timing fields
    # - start_quiz_time: set once when start-quiz arrives
    # - end_quiz_time + total_time_spent: set when end-quiz arrives (event-based, matches ETL)
    if new_event == EventType.start_quiz and not session.get("start_quiz_time"):
        session_update_query.setdefault("$set", {}).update(
            {"start_quiz_time": new_event_obj.get("created_at")}
        )

    if should_update_total_time_spent:
        session_update_query.setdefault("$set", {}).update(
            {"total_time_spent": round(running_total, 2)}
        )

    # Derive time_remaining from time_limit_max and total_time_spent
    response_content = {}
    time_limit_max = session.get("time_limit_max")
    if time_limit_max is None:
        # no meaning of time remaining, we send time_remaining as None
        response_content = {"time_remaining": None}
    if time_limit_max is not None:
        # running_total may still be None if we haven't accumulated any timing yet.
        time_remaining = derive_time_remaining(time_limit_max, running_total or 0)
        session_update_query.setdefault("$set", {}).update(
            {"time_remaining": time_remaining}
        )
        response_content = {"time_remaining": time_remaining}

    # update the document in the sessions collection
    if new_event == EventType.end_quiz:
        session_metrics = session.get("metrics")
        if not has_ended:
            quiz = await get_cached_quiz(session["quiz_id"])
            if quiz is None:
                logger.error(
                    f"Quiz {session['quiz_id']} not found while scoring session {session_id}"
                )
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"quiz {session['quiz_id']} not found",
                )
            if (quiz.get("metadata") or {}).get(
                "quiz_type"
            ) == QuizType.form.value and quiz.get("require_all_questions") is True:
                await _hydrate_required_form_question_details(db, quiz)
                incomplete_positions = _get_incomplete_required_form_positions(
                    quiz, session
                )
                if incomplete_positions:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail={
                            "message": "all required form questions must be answered before submission",
                            "missing_positions": incomplete_positions,
                        },
                    )
            session_metrics = compute_session_metrics(session, quiz)
        session_update_query.setdefault("$set", {}).update(
            {
                "has_quiz_ended": True,
                "metrics": session_metrics,
                "end_quiz_time": new_event_obj.get("created_at"),
                "total_time_spent": round(running_total, 2),
            }
        )
        response_content["metrics"] = session_metrics

    # Fold any per-question updates carried with the event into the SAME write. This lets the
    # frontend's periodic heartbeat send the timer event and its time-spent updates as one
    # request + one DB update instead of two. Writing session_answers.{pos}.{field} is a
    # positional set, so it needs the answer count (for bounds validation) but not the answers
    # array itself — which is why the lightweight read above is sufficient.
    if session_updates.answer_updates:
        # Reject folded answer writes once the attempt has been submitted. A reopened quiz page
        # keeps emitting its heartbeat (dummy/resume) and can carry blank answer_updates that would
        # overwrite the submitted answers in place and zero the student's report. Only the answer
        # payload is final; the bare event itself is still allowed through (so review-mode timing
        # keeps working), which is why this guards the fold rather than the whole request.
        if has_ended:
            error_message = (
                f"Answer writes are not allowed after the quiz has ended for session: {session_id} "
                f"(user: {user_id}, quiz: {quiz_id})"
            )
            logger.error(error_message)
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=error_message,
            )
        try:
            validate_answer_update_bounds(
                session_updates.answer_updates,
                num_answers=session.get("num_answers"),
                session_id=session_id,
            )
        except HTTPException as exc:
            logger.error(f"{exc.detail} (user: {user_id}, quiz: {quiz_id})")
            raise
        session_update_query.setdefault("$set", {}).update(
            build_answer_update_set(
                session_updates.answer_updates,
                drop_updated_at_for_timing_only_items=True,
            )
        )

    # Always bump session-level updated_at for any session change
    session_update_query.setdefault("$set", {}).update(
        {"updated_at": datetime.utcnow()}
    )

    update_filter = {"_id": session_id}
    is_guarded_end = guard_end and new_event == EventType.end_quiz and not has_ended
    if is_guarded_end:
        # exact-match guard: same answers array and events as the ones just scored
        update_filter.update(
            {
                "has_quiz_ended": {"$ne": True},
                "session_answers": read_snapshot["session_answers"],
                "events": read_snapshot["events"],
            }
        )
    elif session_updates.answer_updates:
        # The ended check above can go stale before this write, so the write repeats it.
        update_filter["has_quiz_ended"] = {"$ne": True}
    update_result = await db.sessions.update_one(update_filter, session_update_query)
    if update_result.matched_count == 0:
        if is_guarded_end:
            raise _EndQuizRaced()
        if session_updates.answer_updates:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Answer writes are not allowed after the quiz has ended for session: {session_id}",
            )
    if update_result.modified_count == 0:
        logger.error(f"Failed to update session with id {session_id}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to update session with id {session_id}",
        )

    logger.info(
        f"Updated session with id {session_id} for user: {user_id} and quiz: {quiz_id}"
    )
    return JSONResponse(status_code=status.HTTP_200_OK, content=response_content)


@router.get("/{session_id}", response_model=SessionResponse)
async def get_session(session_id: str):
    logger.info(f"Fetching session with id {session_id}")
    db = get_quiz_db()
    if (session := await db.sessions.find_one({"_id": session_id})) is not None:
        logger.info(f"Found session with id {session_id}")
        if session.get("has_quiz_ended") and session.get("metrics") is None:
            quiz = await get_cached_quiz(session["quiz_id"])
            if quiz is not None:
                session_metrics = compute_session_metrics(session, quiz)
                now = datetime.utcnow()
                update_result = await db.sessions.update_one(
                    {"_id": session_id},
                    {"$set": {"metrics": session_metrics, "updated_at": now}},
                )
                if update_result.acknowledged:
                    session["metrics"] = session_metrics
                    session["updated_at"] = now
        return session

    logger.error(f"Session {session_id} not found")
    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND, detail=f"session {session_id} not found"
    )


@router.get("/user/{user_id}/quiz-attempts", response_model=Dict[str, bool])
async def check_all_quiz_status(user_id: str) -> Dict[str, bool]:
    """
    Check the end status of all quizzes attempted by the user.
    Args:
    - user_id (str): The ID of the user.
    Returns:
    - Dict[str, bool]: A dictionary with quiz IDs as keys and `has_quiz_ended` as boolean values.
    """
    logger.info(f"Fetching all quiz attempts for user {user_id}")
    db = get_quiz_db()

    cursor = await db.sessions.aggregate(
        [
            {"$match": {"user_id": user_id}},
            {"$sort": {"_id": -1}},
            {
                "$group": {
                    "_id": "$quiz_id",
                    "has_quiz_ended": {"$first": "$has_quiz_ended"},
                }
            },
        ]
    )
    user_latest_sessions = await cursor.to_list(length=None)

    # Create a dictionary of quiz end statuses for easy lookup
    latest_sessions_dict = {
        session["_id"]: session["has_quiz_ended"] for session in user_latest_sessions
    }

    logger.info(f"Quiz end statuses for user {user_id}: {latest_sessions_dict}")
    return latest_sessions_dict


@router.get("/{session_id}/reveal/{position_index}", response_model=None)
async def reveal_correct_answer(
    session_id: str,
    position_index: int,
):
    """
    Homework reveal endpoint.
    After a student submits an answer, FE calls this endpoint to fetch the raw
    correct answer (and solution if enabled) for that one question.
    """
    db = get_quiz_db()
    session = await db.sessions.find_one({"_id": session_id})
    if session is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"session {session_id} not found",
        )

    quiz_id = session.get("quiz_id")
    quiz = await get_cached_quiz(quiz_id)
    if quiz is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"quiz {quiz_id} not found"
        )

    quiz_type = (quiz.get("metadata") or {}).get("quiz_type")
    if quiz_type != QuizType.homework.value:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="reveal is only allowed for homework quizzes",
        )

    answers = session.get("session_answers") or []
    if position_index < 0 or position_index >= len(answers):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="position_index out of bounds",
        )

    session_answer = answers[position_index] or {}
    if not _is_answer_submitted(session_answer.get("answer")):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="answer not submitted yet for this position",
        )

    question_id = session_answer.get("question_id")
    if not question_id:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="session answer missing question_id",
        )

    q_key = cache_key("question", question_id)
    question = await cache_get(q_key)
    if question is None:
        question = await db.questions.find_one({"_id": question_id})
        if question is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"question {question_id} not found",
            )
        await cache_set(q_key, question)

    display_solution = quiz.get("display_solution", True) is not False
    response = {
        "question_id": question_id,
        "correct_answer": question.get("correct_answer"),
        "solution": question.get("solution", []) if display_solution else [],
    }
    return JSONResponse(
        status_code=status.HTTP_200_OK, content=jsonable_encoder(response)
    )
