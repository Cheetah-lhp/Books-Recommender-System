"""Session hybrid bundle export, runtime fallbacks and the model-service endpoints."""

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "model"))

from books_recommender.serving.api import (  # noqa: E402
    RecommendationRequest,
    SessionRequest,
    create_app,
)
from books_recommender.serving.session_runtime import (  # noqa: E402
    SessionBundleError,
    SessionHybridRecommender,
    bundle_ready,
)
from books_recommender.session_hybrid import features as F  # noqa: E402
from books_recommender.session_hybrid.export import export  # noqa: E402

N_ITEMS = 6
MAXLEN = 6
MODEL_CFG = {"d": 8, "n_layers": 1, "n_heads": 2, "dropout": 0.0}


def book(item):
    """Representative edition id of an item; ``book(item) + 1000`` is a second edition."""
    return 100 + item


@pytest.fixture(scope="module")
def bundle(tmp_path_factory):
    torch = pytest.importorskip("torch")
    lgb = pytest.importorskip("lightgbm")
    from books_recommender.session_hybrid.models import BERT4Rec, SASRec

    root = tmp_path_factory.mktemp("session")
    results, data, books, out = (root / n for n in ("results", "data", "books", "bundle"))
    for folder in (results, data, books):
        folder.mkdir()

    items = np.arange(1, N_ITEMS + 1)
    pd.DataFrame(
        {
            "item_idx": items,
            "item_key": items * 10,
            "rep_book_id": [book(i) for i in items],
            "author_idx": [1, 1, 1, 2, 0, 0],
            "series_idx": [0] * N_ITEMS,
            "genre_idx": [1] * N_ITEMS,
            "train_pop": items * 3,
            "log_ratings": items * 0.5,
            "avg_rating": [4.0] * N_ITEMS,
            "pub_year": [2000.0, np.nan, 2001.0, 2002.0, 2003.0, 2004.0],
            "log_pop_interactions": items * 1.0,
            "n_editions": [2] * N_ITEMS,
        }
    ).to_parquet(data / "item_meta.parquet")
    (data / "stats.json").write_text(json.dumps({"n_items": N_ITEMS}))
    editions = [(book(i), str(i * 10)) for i in items]
    editions += [(book(i) + 1000, str(i * 10)) for i in items]
    pd.DataFrame(editions, columns=["book_id", "work_id"]).to_parquet(books / "part.parquet")

    pd.DataFrame(
        {"item_idx": [1, 2, 2], "neighbor_idx": [3, 3, 4], "sim": [0.5, 0.2, 0.9]}
    ).to_parquet(results / "covis_topk.parquet")

    torch.manual_seed(0)
    side = {"author_idx": torch.tensor([0, 1, 1, 1, 2, 0, 0])}
    torch.save(SASRec(N_ITEMS, MAXLEN, **MODEL_CFG).state_dict(), results / "sasrec.pt")
    torch.save(
        SASRec(N_ITEMS, MAXLEN, side_tables=side, **MODEL_CFG).state_dict(),
        results / "sasrec_f.pt",
    )
    torch.save(BERT4Rec(N_ITEMS, MAXLEN, **MODEL_CFG).state_dict(), results / "bert4rec.pt")

    rng = np.random.default_rng(0)
    x = rng.random((200, len(F.FEATS)))
    y = (x[:, 0] > 0.5).astype(int)
    ranker = lgb.train(
        {"objective": "lambdarank", "verbose": -1, "min_data_in_leaf": 5},
        lgb.Dataset(x, y, group=[20] * 10, feature_name=F.FEATS),
        num_boost_round=3,
    )
    ranker.save_model(str(results / "lgbm_ranker.txt"))

    config = {
        "covis": {"gap_h": 720, "alpha": 0.0, "decay": 0.8},
        "hybrid": {
            "weighted_beta_covis": 0.3,
            "dynamic_betas_by_hist_bucket": {"a": 0.3, "b": 0.2},
        },
        "cfg": {
            "MAXLEN": MAXLEN,
            "CAND_N": 4,
            "COVIS_LAST_N": 10,
            "HIST_BUCKETS": [0, 5, 10**9],
            "SASREC": MODEL_CFG,
            "SASREC_F": {**MODEL_CFG, "side": ["author_idx"]},
            "BERT4REC": MODEL_CFG,
        },
    }
    (results / "best_config.json").write_text(json.dumps(config))
    # the web catalog only has the second edition of item 3 and has no item 6
    web_ids = root / "web_ids.txt"
    shown = [book(1), book(2), book(3) + 1000, book(4), book(5)]
    web_ids.write_text("\n".join(map(str, shown)))
    export(results, data, books, out, web_ids)
    return out


def events(*items):
    return [{"book_id": str(book(i)), "ts": 3600.0 * n} for n, i in enumerate(items)]


def test_covis_only_matches_hand_computed_scores_and_maps_editions(bundle):
    assert bundle_ready(bundle)
    model = SessionHybridRecommender(bundle, load_models=False)
    # item 1 is one step older (weight 0.8): score(3) = 0.8*0.5 + 0.2, score(4) = 0.9
    request = [{"book_id": str(book(1) + 1000)}, {"book_id": str(book(2))}]
    result = model.recommend(request)
    assert result["mode"] == "covis_only" and result["degraded"]
    assert [b["item_idx"] for b in result["books"]] == [4, 3]
    assert [b["score"] for b in result["books"]] == pytest.approx([0.9, 0.6])
    assert result["books"][1]["id"] == str(book(3) + 1000)  # edition the web can show


def test_history_excluded_and_unknown_books_are_not_recommended(bundle):
    model = SessionHybridRecommender(bundle)
    result = model.recommend(events(1, 2), exclude_book_ids=[str(book(4))])
    got = {b["item_idx"] for b in result["books"]}
    assert result["mode"] == "stacking" and not result["degraded"]
    assert got and not got & {1, 2, 4, 6}  # seen, excluded and not in the web catalog
    assert model.recommend([{"book_id": "999999"}, {"book_id": "x"}])["mode"] == "empty"


def test_stacking_features_follow_the_history(bundle):
    model = SessionHybridRecommender(bundle)
    history = np.array([1, 2])
    pool, scores, _, _, matrix = model.score_pool(history, hist_len=7, last_gap_h=1.0)
    assert len(pool) == len(scores) and matrix.shape == (len(pool), len(F.FEATS))
    row = dict(zip(F.FEATS, matrix[list(pool).index(3)], strict=True))
    assert row["covis"] == pytest.approx(0.6)
    assert row["covis_rank"] == 2 and row["covis_links"] == 2 and row["covis_n_cands"] == 2
    assert row["hist_len"] == 7 and row["last_gap_h"] == 1.0
    assert row["same_author"] == 2  # items 1, 2 and 3 share an author
    assert row["log_train_pop"] == pytest.approx(np.log1p(9))


def test_missing_ranker_or_checkpoint_degrades(bundle, tmp_path):
    import shutil

    copy = tmp_path / "copy"
    shutil.copytree(bundle, copy)
    (copy / "ranker.txt").unlink()
    weighted = SessionHybridRecommender(copy)
    assert weighted.mode == "weighted"
    assert weighted.recommend(events(1, 2))["books"]
    (copy / "sasrec_f.pt").unlink()
    fallback = SessionHybridRecommender(copy)
    assert fallback.mode == "covis_only" and fallback.health()["session_degraded"]
    with pytest.raises(SessionBundleError):
        SessionHybridRecommender(tmp_path / "nothing")


class FakeEngine:
    manifest = {"run_id": "remote-demo"}
    ranker = "rrf"
    available_languages = ["en", "vi"]

    def recommend(self, payload, mapping, limit):
        return {"books": [{"id": "1", "work_id": "10"}], "ranking": self.ranker}


class FakeSession:
    def recommend(self, events, limit, exclude_book_ids, hist_total):
        return {
            "books": [],
            "events": events,
            "exclude": list(exclude_book_ids),
            "hist_total": hist_total,
        }


class FakeResolver:
    def resolve(self, ids):
        return {}

    def close(self):
        pass


def _endpoint(app, path):
    return next(route.endpoint for route in app.routes if route.path == path)


def test_model_serves_rrf_and_separate_session_endpoint(tmp_path):
    app = create_app(tmp_path, engine=FakeEngine(), resolver=FakeResolver(), api_key="secret")
    app.state.engine = FakeEngine()
    app.state.resolver = FakeResolver()
    app.state.session = FakeSession()
    health = _endpoint(app, "/health")()
    assert health["run_id"] == "remote-demo"
    assert health["ranking"] == "rrf"
    result = _endpoint(app, "/recommend")(
        RecommendationRequest(), authorization="Bearer secret", accept_language=None
    )
    assert result["ranking"] == "rrf"
    session = _endpoint(app, "/session/recommend")(
        SessionRequest(
            events=[{"book_id": "123", "event_type": "medium", "ts": 5.0}],
            exclude=["2"],
            hist_total=9,
        ),
        authorization="Bearer secret",
    )
    assert session["events"][0] == {"book_id": "123", "event_type": "medium", "ts": 5.0}
    assert session["exclude"] == ["2"] and session["hist_total"] == 9
    with pytest.raises(HTTPException) as denied:
        _endpoint(app, "/session/recommend")(SessionRequest(), authorization=None)
    assert denied.value.status_code == 401


def test_weighted_multigenre_sasrec_and_genre_sim_feature(tmp_path):
    torch = pytest.importorskip("torch")
    from books_recommender.session_hybrid.models import SASRec

    # 3 items + padding row 0 across 4 genres; item 1 & 2 share [0.8, 0.6] L2-normed genre profile
    g_table = torch.tensor(
        [
            [0.0, 0.0, 0.0, 0.0],
            [0.8, 0.6, 0.0, 0.0],
            [0.8, 0.6, 0.0, 0.0],
            [0.0, 0.0, 1.0, 0.0],
        ],
        dtype=torch.float32,
    )
    model = SASRec(3, 4, side_tables={"genre_weights": g_table}, **MODEL_CFG)
    state = model.state_dict()
    reloaded = SASRec(
        3,
        4,
        side_tables={k[4:]: v for k, v in state.items() if k.startswith("tbl_")},
        **MODEL_CFG,
    )
    reloaded.load_state_dict(state)
    with torch.inference_mode():
        mat = reloaded.item_matrix()
        assert mat.shape == (4, MODEL_CFG["d"])

    item_table = {
        "author_idx": np.array([0, 1, 2, 3], dtype=np.int64),
        "series_idx": np.zeros(4, dtype=np.int64),
        "genre_idx": np.array([0, 1, 1, 3], dtype=np.int64),
        "genre_vec": g_table.numpy(),
        **{k: np.zeros(4, dtype=np.float32) for k in F.ITEM_FEATS},
    }
    pool = np.array([2, 3], dtype=np.int64)
    covis = (np.empty(0, np.int64), np.empty(0, np.float32), np.empty(0, np.float32))
    seq_scores = {n: np.zeros(2, dtype=np.float32) for n in F.SEQ_MODELS}
    fm = F.feature_matrix(pool, covis, seq_scores, np.array([1]), 1, 0.5, item_table, last_n=5)
    sim_col = fm[:, F.FEATS.index("genre_sim")]
    assert sim_col[0] == pytest.approx(1.0, abs=1e-5)
    assert sim_col[1] == pytest.approx(0.0, abs=1e-5)
    # Legacy ranker feature list (without genre_sim) remains supported
    legacy_fm = F.feature_matrix(
        pool, covis, seq_scores, np.array([1]), 1, 0.5, item_table, last_n=5, feat_names=F.LEGACY_FEATS
    )
    assert legacy_fm.shape == (2, len(F.LEGACY_FEATS))


def test_missing_session_bundle_returns_503(tmp_path):
    app = create_app(tmp_path, engine=FakeEngine(), resolver=FakeResolver())
    app.state.session = None
    with pytest.raises(HTTPException) as unavailable:
        _endpoint(app, "/session/recommend")(SessionRequest(), authorization=None)
    assert unavailable.value.status_code == 503
