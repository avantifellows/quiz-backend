from fastapi import APIRouter, status, HTTPException
from fastapi.responses import JSONResponse
from fastapi.encoders import jsonable_encoder
from database import get_quiz_db
from models import UpdateSessionAnswer
from utils import remove_optional_unset_args
from services.session_answer_updates import (
    validate_answer_updates_before_read,
    validate_answer_update_bounds,
    build_answer_update_set,
    session_answers_meta_projection,
)
from logger_config import get_logger
from typing import List, Tuple
from datetime import datetime

router = APIRouter(prefix="/session_answers", tags=["Session Answers"])
logger = get_logger()


@router.patch("/{session_id}/update-multiple-answers", response_model=None)
async def update_session_answers_at_specific_positions(
    session_id: str, positions_and_answers: List[Tuple[int, UpdateSessionAnswer]]
):
    """
    Update session answers in a session at specific position indices.

    Path Params:
    session_id - the id of the session

    Function Params:
    positions_and_answers - a list of tuples that contain the position index and the corresponding session answer object.
    """
    log_message = f"Updating multiple session answers for session: {session_id}"

    # Pre-DB validation: empty batch
    if len(positions_and_answers) == 0:
        error_message = (
            "No position-answer pairs were provided in the batch update request"
        )
        logger.error(error_message)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=error_message,
        )

    try:
        validate_answer_updates_before_read(positions_and_answers)
    except HTTPException as exc:
        logger.error(f"{exc.detail} (session: {session_id})")
        raise

    # Lightweight DB read: fetch only metadata instead of full session document
    db = get_quiz_db()
    pipeline = [
        {"$match": {"_id": session_id}},
        {
            "$project": {
                "_id": 0,
                "user_id": 1,
                "quiz_id": 1,
                "has_quiz_ended": 1,
                **session_answers_meta_projection(),
            }
        },
    ]
    cursor = await db.sessions.aggregate(pipeline)
    result = await cursor.to_list(length=None)
    if len(result) == 0:
        session_id_error_message = f"Received multiple session_answer update request, but provided session with id {session_id} not found"
        logger.error(session_id_error_message)
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=session_id_error_message,
        )

    session_meta = result[0]
    user_id, quiz_id = session_meta["user_id"], session_meta["quiz_id"]
    log_message += f"(user: {user_id}, quiz: {quiz_id})"
    logger.info(log_message)

    # Reject answer writes once the attempt has been submitted. A reopened quiz page (a second
    # login or a reload after end-quiz) replays the whole answers array as blanks, which would
    # otherwise overwrite the submitted answers in place and zero the student's report. The attempt
    # is final once has_quiz_ended is True, so a 409 here is the authoritative stop.
    if session_meta.get("has_quiz_ended") is True:
        error_message = (
            f"Answer writes are not allowed after the quiz has ended for session: {session_id} "
            f"(user: {user_id}, quiz: {quiz_id})"
        )
        logger.error(error_message)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=error_message,
        )

    # Post-read validation (answers array exists + positions in bounds)
    try:
        validate_answer_update_bounds(
            positions_and_answers,
            num_answers=session_meta["num_answers"],
            session_id=session_id,
        )
    except HTTPException as exc:
        logger.error(f"{exc.detail} (user: {user_id}, quiz: {quiz_id})")
        raise

    setQuery = build_answer_update_set(positions_and_answers)
    # bump session-level updated_at whenever any answer changes
    setQuery["updated_at"] = datetime.utcnow()
    # The ended check above can go stale before this write, so the write repeats it: an answer
    # must never land after End Test has scored the attempt.
    result = await db.sessions.update_one(
        {"_id": session_id, "has_quiz_ended": {"$ne": True}}, {"$set": setQuery}
    )
    if result.matched_count == 0:
        error_message = f"Answer writes are not allowed after the quiz has ended for session: {session_id} (user: {user_id}, quiz: {quiz_id})"
        logger.error(error_message)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=error_message,
        )
    if result.modified_count == 0:
        error_message = f"Failed to update multiple session answers for session: {session_id} (user: {user_id} and quiz: {quiz_id})"
        logger.error(error_message)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=error_message,
        )

    logger.info(
        f"Updated multiple session answers for session: {session_id} (user: {user_id} and quiz: {quiz_id})"
    )
    return JSONResponse(status_code=status.HTTP_200_OK, content=None)


@router.patch("/{session_id}/{position_index}", response_model=None)
async def update_session_answer_in_a_session(
    session_id: str, position_index: int, session_answer: UpdateSessionAnswer
):
    """
    Update a session answer in a session by its position index in the session answers array
    Path Params:
    session_id - the id of the session
    position_index - the position index of the session answer in the session answers array. This corresponds to the position of the question in the quiz
    """
    log_message = f"Updating session answer for session: {session_id} at position: {position_index}. The answer is {session_answer.answer}. Visited is {session_answer.visited}. Time spent is {session_answer.time_spent} seconds. Marked for review status is {session_answer.marked_for_review}."

    # Pre-DB validation: empty payload (__fields_set__ check before Pydantic model is converted to dict)
    business_fields = {"answer", "visited", "time_spent", "marked_for_review"}
    if not (session_answer.model_fields_set & business_fields):
        error_message = "Empty payload: at least one business field (answer, visited, time_spent, marked_for_review) must be provided"
        logger.error(error_message)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=error_message,
        )

    # Pre-DB validation: negative index
    if position_index < 0:
        error_message = f"Provided position index {position_index} is negative"
        logger.error(error_message)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=error_message,
        )

    session_answer = remove_optional_unset_args(session_answer)
    session_answer = jsonable_encoder(session_answer)

    logger.info(log_message)

    # constructing the $set query for mongodb
    setQuery = {}
    for key, value in session_answer.items():
        setQuery[f"session_answers.{position_index}.{key}"] = value

    # bump session-level updated_at whenever any answer changes
    setQuery["updated_at"] = datetime.utcnow()

    # One conditional write instead of read-then-write. The filter carries every check the old
    # read made: the session exists, the attempt has not ended (`$ne: True` keeps legacy documents
    # without has_quiz_ended writable, exactly like the old `is True` test), and the position is
    # inside the answers array. Because the check and the write are one atomic operation, an answer
    # racing end-quiz can no longer land after scoring: it gets the 409 instead.
    db = get_quiz_db()
    conditional_filter = {
        "_id": session_id,
        "has_quiz_ended": {"$ne": True},
        f"session_answers.{position_index}": {"$exists": True},
    }
    result = await db.sessions.update_one(conditional_filter, {"$set": setQuery})

    if result.matched_count == 0:
        # Miss path only (errors and races): a ~100-byte projected read decides which of today's
        # errors applies, in today's order: 404 no session, 409 ended, 404 no answers, 400 bounds.
        cursor = await db.sessions.aggregate(
            [
                {"$match": {"_id": session_id}},
                {
                    "$project": {
                        "_id": 0,
                        "user_id": 1,
                        "quiz_id": 1,
                        "has_quiz_ended": 1,
                        **session_answers_meta_projection(),
                    }
                },
            ]
        )
        meta_rows = await cursor.to_list(length=None)
        if not meta_rows:
            logger.error(
                f"Received session_answer update request, but provided session with id {session_id} not found"
            )
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Received session_answer update request, but provided session with id {session_id} not found",
            )
        session_meta = meta_rows[0]
        user_id, quiz_id = session_meta.get("user_id"), session_meta.get("quiz_id")
        if session_meta.get("has_quiz_ended") is True:
            error_message = (
                f"Answer writes are not allowed after the quiz has ended for session: {session_id} "
                f"(user: {user_id}, quiz: {quiz_id}), position: {position_index}"
            )
            logger.error(error_message)
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=error_message,
            )
        if session_meta.get("num_answers") is None:
            logger.error(
                f"No session answers found in the session with id {session_id}, for user: {user_id} and quiz: {quiz_id}"
            )
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No session answers found in the session with id {session_id}",
            )
        if position_index >= session_meta["num_answers"]:
            logger.error(
                f"Provided position index {position_index} is out of bounds of length of the session answers array"
            )
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Provided position index {position_index} is out of bounds of length of the session answers array",
            )
        # The document changed between the write and the read (a race). Fail the same way the
        # old code failed an unmodified write; the client already treats 500 as "not saved".
        logger.error(
            f"Failed to update session answer for session: {session_id} (user: {user_id} and quiz: {quiz_id}), position: {position_index}"
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to update session answer for session: {session_id}, position: {position_index}",
        )

    if result.modified_count == 0:
        logger.error(
            f"Failed to update session answer for session: {session_id}, position: {position_index}"
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to update session answer for session: {session_id}, position: {position_index}",
        )

    logger.info(
        f"Updated session answer for session: {session_id}, position: {position_index}"
    )
    return JSONResponse(status_code=status.HTTP_200_OK, content=None)


@router.get("/{session_id}/{position_index}", response_model=None)
async def get_session_answer_from_a_session(session_id: str, position_index: int):
    logger.info(
        f"Getting session answer for session: {session_id}, position: {position_index}"
    )
    db = get_quiz_db()
    pipeline = [
        {
            "$match": {  # match the session with the provided session_id
                "_id": session_id
            }
        },
        {
            "$project": {  # project the required element from session_answers array
                "_id": 0,
                "session_answer": {
                    "$arrayElemAt": ["$session_answers", position_index]
                },
            }
        },
    ]
    cursor = await db.sessions.aggregate(pipeline)
    aggregation_result = await cursor.to_list(length=None)
    if len(aggregation_result) == 0:
        logger.error(
            f"Either session_id {session_id} is wrong or position_index {position_index} is out of bounds"
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Either session_id {session_id} is wrong or position_index {position_index} is out of bounds",
        )

    logger.info(
        f"Retrieved session answer for session: {session_id}, position: {position_index}"
    )
    return JSONResponse(
        status_code=status.HTTP_200_OK, content=aggregation_result[0]["session_answer"]
    )
