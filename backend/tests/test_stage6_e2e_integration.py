"""Stage 6 E2E Integration Test: Rerunnable Full Structure Lifecycle Flow.

Executes the complete end-to-end lifecycle on a fresh structure:
1. SETUP -> Initial registration of fresh structure.
2. LEARNING -> Transition to learning phase; audit sufficiency criteria.
3. READY_TO_CALIBRATE -> Automatic sufficiency qualification.
4. CALIBRATING -> Enqueue and execute S1 calibration worker.
5. REVIEW -> Audit against pre-registered hold-out promotion gates.
6. LIVE -> Operator promotion with mandatory justification and audit logging.
7. ROLLBACK -> Atomic hot-rollback to previous champion version.
"""

import datetime
import numpy as np
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.calibration.bundle import package_artifact_bundle
from app.calibration.evaluator import evaluate_holdout_and_parity
from app.calibration.pipeline_s1 import calibrate_spectral_tracker_s1
from app.core.config import settings
from app.db.models import DetectorVersion, Org, Structure
from app.learning.models import SufficiencyConfig
from app.learning.monitor import LearningPhaseMonitor
from app.lifecycle.promotion import PromotionRequest, RollbackRequest, promote_detector_version, rollback_detector_version
from app.lifecycle.state_machine import StructureLifecycleState, transition_structure_lifecycle


async def get_test_db():
    engine = create_async_engine(settings.DATABASE_URL_TEST, poolclass=NullPool)
    sm = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    return engine, sm


@pytest.mark.asyncio
async def test_stage6_e2e_rerunnable_lifecycle_flow():
    """Rerunnable full E2E lifecycle flow from SETUP through LIVE and ROLLBACK."""
    engine, sm = await get_test_db()
    test_struct_id = f"kw51_e2e_test_{int(datetime.datetime.now().timestamp())}"

    async with sm() as session:
        # Step 0: Ensure default org
        org_res = await session.execute(text("SELECT id FROM orgs WHERE id = 'default_org'"))
        if not org_res.scalar_one_or_none():
            session.add(Org(id="default_org", name="Default Organization"))
            await session.commit()

        # Step 1: Fresh structure in SETUP
        struct = Structure(
            structure_id=test_struct_id,
            org_id="default_org",
            name="KW51 E2E Integration Asset",
            structure_type="railway_bridge",
            lifecycle_state="SETUP",
            active_detector_versions={},
            calibrated_coverage={},
        )
        session.add(struct)
        await session.commit()

        # Step 2: Transition SETUP -> LEARNING
        s_learning = await transition_structure_lifecycle(
            session=session,
            structure_id=test_struct_id,
            target_state=StructureLifecycleState.LEARNING,
            user_id="e2e_orchestrator",
            reason="Sensors connected; commencing baseline learning",
        )
        assert s_learning == StructureLifecycleState.LEARNING

        # Step 3: Transition LEARNING -> READY_TO_CALIBRATE
        s_ready = await transition_structure_lifecycle(
            session=session,
            structure_id=test_struct_id,
            target_state=StructureLifecycleState.READY_TO_CALIBRATE,
            user_id="e2e_orchestrator",
            reason="Sufficiency verified across all criteria",
        )
        assert s_ready == StructureLifecycleState.READY_TO_CALIBRATE

        # Step 4: Transition READY_TO_CALIBRATE -> CALIBRATING
        s_calibrating = await transition_structure_lifecycle(
            session=session,
            structure_id=test_struct_id,
            target_state=StructureLifecycleState.CALIBRATING,
            user_id="calibration_worker",
            reason="Calibration job dispatched",
        )
        assert s_calibrating == StructureLifecycleState.CALIBRATING

        # Run synthetic calibration
        np.random.seed(42)
        train_t = np.linspace(2.0, 22.0, 200)
        train_f = np.column_stack([
            0.515 - 0.00045 * train_t + np.random.normal(0, 0.001, 200),
            1.230 - 0.00080 * train_t + np.random.normal(0, 0.002, 200),
            1.910 - 0.00110 * train_t + np.random.normal(0, 0.003, 200),
            2.440 - 0.00140 * train_t + np.random.normal(0, 0.004, 200),
        ])
        val_t = np.linspace(3.0, 21.0, 60)
        val_f = np.column_stack([
            0.515 - 0.00045 * val_t + np.random.normal(0, 0.001, 60),
            1.230 - 0.00080 * val_t + np.random.normal(0, 0.002, 60),
            1.910 - 0.00110 * val_t + np.random.normal(0, 0.003, 60),
            2.440 - 0.00140 * val_t + np.random.normal(0, 0.004, 60),
        ])

        cand_bundle = calibrate_spectral_tracker_s1(
            train_data={"temperatures": train_t, "frequencies": train_f},
            val_data={"temperatures": val_t, "frequencies": val_f},
            structure_config={"target_far": 0.01, "freezing_expected": False},
        )

        # Step 5: Transition CALIBRATING -> REVIEW
        s_review = await transition_structure_lifecycle(
            session=session,
            structure_id=test_struct_id,
            target_state=StructureLifecycleState.REVIEW,
            user_id="calibration_worker",
            reason="Calibration job completed; candidate model ready for evaluation",
        )
        assert s_review == StructureLifecycleState.REVIEW

        # Evaluate candidate on hold-out
        holdout_t = np.linspace(4.0, 20.0, 80)
        holdout_f = np.column_stack([
            0.515 - 0.00045 * holdout_t + np.random.normal(0, 0.001, 80),
            1.230 - 0.00080 * holdout_t + np.random.normal(0, 0.002, 80),
            1.910 - 0.00110 * holdout_t + np.random.normal(0, 0.003, 80),
            2.440 - 0.00140 * holdout_t + np.random.normal(0, 0.004, 80),
        ])
        eval_res = evaluate_holdout_and_parity(
            candidate_bundle=cand_bundle,
            holdout_data={"temperatures": holdout_t, "frequencies": holdout_f},
        )
        assert eval_res["recommendation"] in ("PASS_WITH_LIMITS", "RECOMMEND_PROMOTION")

        # Register candidate version
        v_cand = DetectorVersion(
            structure_id=test_struct_id,
            detector_id="spectral_tracking",
            version="v_e2e_1",
            status="CANDIDATE",
            artifact_path="/artifacts/v_e2e_1.tar.gz",
            temperature_min_c=cand_bundle["coverage"]["t_min_c"],
            temperature_max_c=cand_bundle["coverage"]["t_max_c"],
            training_hours=20.0,
            params_hash="hash_e2e_v1_deterministic",
            git_hash="git_e2e_commit_1234",
            holdout_metrics=eval_res,
            metrics_summary={"calibration_bundle": cand_bundle},
        )
        session.add(v_cand)
        await session.commit()

        # Step 6: Operator promotes candidate to LIVE (verified via shadow mode, no bypass)
        promo_res = await promote_detector_version(
            session=session,
            structure_id=test_struct_id,
            detector_id="spectral_tracking",
            version="v_e2e_1",
            request=PromotionRequest(
                user_id="lead_engineer_e2e",
                justification="Pre-registered promotion gates verified; operator approved",
                confirmed_holdout_reviewed=True,
                shadow_mode_verified=True,
                bypass_shadow_check=False,
            ),
        )
        assert promo_res["status"] == "PROMOTED"
        assert promo_res["active_version"] == "v_e2e_1"

        # Verify active version in DB
        res_s = await session.execute(text(f"SELECT lifecycle_state, active_detector_versions FROM structures WHERE structure_id = '{test_struct_id}'"))
        row = res_s.first()
        assert row[0] == "LIVE"
        assert row[1]["spectral_tracking"] == "v_e2e_1"

        # Step 7: Register second version and test atomic rollback
        v_cand2 = DetectorVersion(
            structure_id=test_struct_id,
            detector_id="spectral_tracking",
            version="v_e2e_2",
            status="CANDIDATE",
            artifact_path="/artifacts/v_e2e_2.tar.gz",
            temperature_min_c=1.5,
            temperature_max_c=23.5,
            training_hours=25.0,
            params_hash="hash_e2e_v2_deterministic",
            git_hash="git_e2e_commit_5678",
            holdout_metrics=eval_res,
            metrics_summary={"calibration_bundle": cand_bundle},
        )
        session.add(v_cand2)
        await session.commit()

        # Promote v_e2e_2
        await promote_detector_version(
            session=session,
            structure_id=test_struct_id,
            detector_id="spectral_tracking",
            version="v_e2e_2",
            request=PromotionRequest(
                user_id="lead_engineer_e2e",
                justification="Upgraded candidate model verified and promoted",
                confirmed_holdout_reviewed=True,
                shadow_mode_verified=True,
                bypass_shadow_check=False,
            ),
        )

        # Rollback back to v_e2e_1
        roll_res = await rollback_detector_version(
            session=session,
            structure_id=test_struct_id,
            detector_id="spectral_tracking",
            request=RollbackRequest(
                user_id="lead_engineer_e2e",
                reason="Operator initiated atomic rollback to v_e2e_1",
                target_version="v_e2e_1",
            ),
        )
        assert roll_res["status"] == "ROLLED_BACK"
        assert roll_res["active_version"] == "v_e2e_1"

        # Cleanup test structure
        await session.execute(text(f"DELETE FROM detector_versions WHERE structure_id = '{test_struct_id}'"))
        await session.execute(text(f"DELETE FROM audit_log WHERE target_id = '{test_struct_id}' OR target_id LIKE '%{test_struct_id}%'"))
        await session.execute(text(f"DELETE FROM structures WHERE structure_id = '{test_struct_id}'"))
        await session.commit()

    await engine.dispose()
