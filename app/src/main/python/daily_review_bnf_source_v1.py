"""daily_review_bnf_source_v1: the evening review's READ-ONLY view of the BNF Paper plan store.

Deliberately a separate, neutrally named module: the legacy brain must have no import edge into the BNF decision authority
(tests/test_bnf_single_authority_v1.Isolation), and the review needs none -- it only reads the durable plan records, decides nothing and
writes nothing. The brain imports THIS module; this module is the single sanctioned reader."""
import os


def outcomes(session_date, state_dir):
    """([review rows], status). Never raises. `state_dir` is the index-authority state dir; the plan store lives beside it in the
    files dir, exactly like the single-leg sibling store."""
    try:
        if not isinstance(state_dir, str):
            return [], 'NO_STATE_DIR'
        import bnf_paper_entry_v1 as bpe
        files_dir = os.path.dirname(os.path.normpath(state_dir))
        return bpe.review_outcomes(files_dir, str(session_date)[:10])
    except Exception as exc:
        return [], 'UNREADABLE:' + type(exc).__name__


def original_outlooks(session_date,state_dir):
    """A distinct report input, never passed as actual Paper trades."""
    try:
        if not isinstance(state_dir,str):
            return []
        import bnf_paper_entry_v1 as bpe
        return bpe.original_outlooks(os.path.dirname(os.path.normpath(state_dir)),str(session_date)[:10])
    except Exception as exc:
        return [{"status":"ORIGINAL_REPLAY_UNAVAILABLE","reason":type(exc).__name__}]
