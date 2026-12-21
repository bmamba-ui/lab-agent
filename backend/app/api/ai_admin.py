"""第六阶段 · 管理端智能决策与业务分析只读 REST API（严格限管理员角色）。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.common.response import Response
from app.database import get_db
from app.dependencies.auth import get_current_admin
from app.models.user import User
from app.services.admin_analytics import (
    analyze_equipment_utilization,
    analyze_lab_utilization,
    analyze_peak_hours,
    analyze_pending_review_queue,
    detect_reservation_anomalies,
    generate_operations_report,
    generate_scheduling_advice,
    list_sql_audit_logs,
    simulate_maintenance_or_closure_impact,
)

router = APIRouter(prefix="/admin/analytics")


@router.get("/report")
def get_admin_operations_report(
    days: int = Query(30, ge=1, le=365),
    date_from: str | None = Query(None, max_length=10),
    date_to: str | None = Query(None, max_length=10),
    period_label: str | None = Query(None, max_length=40),
    current_user: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """管理员专用：自动生成周报/月报/指定周期运行分析报告与可视化图表。"""
    return Response.success(
        data=generate_operations_report(
            db,
            days=days,
            date_from=date_from,
            date_to=date_to,
            period_label=period_label,
        )
    )


@router.get("/review-queue")
def get_admin_review_queue_analysis(
    limit: int = Query(20, ge=1, le=50),
    current_user: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """管理员专用：待审核预约风险识别与优先队列汇总。"""
    return Response.success(data=analyze_pending_review_queue(db, limit=limit))


@router.get("/utilization")
def get_admin_utilization_analysis(
    days: int = Query(30, ge=1, le=365),
    date_from: str | None = Query(None, max_length=10),
    date_to: str | None = Query(None, max_length=10),
    lab_keyword: str = Query("", max_length=60),
    current_user: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """管理员专用：实验室与设备利用率、高峰时段及异常预约综合统计（全维度共享同一时间窗）。"""
    lab_util = analyze_lab_utilization(
        db, days=days, date_from=date_from, date_to=date_to
    )
    eq_util = analyze_equipment_utilization(
        db,
        days=days,
        date_from=date_from,
        date_to=date_to,
        lab_keyword=lab_keyword,
    )
    peak_hours = analyze_peak_hours(
        db, days=days, date_from=date_from, date_to=date_to
    )
    anomalies = detect_reservation_anomalies(
        db, days=days, date_from=date_from, date_to=date_to
    )
    advice = generate_scheduling_advice(
        db,
        days=days,
        date_from=date_from,
        date_to=date_to,
        lab_stat=lab_util,
        eq_stat=eq_util,
        peak_stat=peak_hours,
        anom_stat=anomalies,
    )
    return Response.success(
        data={
            "labUtilization": lab_util,
            "equipmentUtilization": eq_util,
            "peakHours": peak_hours,
            "anomalies": anomalies,
            "advice": advice["advice"],
        }
    )


@router.get("/sql-audit")
def get_admin_sql_audit_logs(
    status: str | None = Query(None, max_length=20),
    user_id: int | None = Query(None, ge=1),
    limit: int = Query(50, ge=1, le=100),
    current_user: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """管理员专用：查看受控只读 SQL 统计查询审计日志（含成功、拦截与异常记录）。"""
    return Response.success(
        data=list_sql_audit_logs(db, status=status, user_id=user_id, limit=limit)
    )


@router.get("/impact-simulation")
def get_admin_impact_simulation(
    lab_keyword: str = Query("", max_length=60),
    equipment_keyword: str = Query("", max_length=60),
    target_date: str | None = Query(None, max_length=10),
    days: int = Query(14, ge=1, le=30),
    current_user: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """管理员专用：模拟实验室临时关闭或设备维修对未结束预约的影响面与可替代资源。"""
    return Response.success(
        data=simulate_maintenance_or_closure_impact(
            db,
            lab_keyword=lab_keyword,
            equipment_keyword=equipment_keyword,
            target_date=target_date,
            days=days,
            include_alternatives=True,
        )
    )
