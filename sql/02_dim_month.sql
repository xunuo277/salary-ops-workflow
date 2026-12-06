-- 多维度月度汇总：同一份明细，按大区 / 办事处 / 岗位三种维度各汇总一遍
-- 用 union all 摊成"维度类型 + 维度值"长表，好处是后续指标计算只写一遍 SQL，
-- 加一个新维度（例如职级）只需再加一个 union 分支。
create or replace view v_dim_month as
select
    dim_type,
    dim_value,
    month,
    count(distinct employee_id) as headcount,
    sum(net_pay) as net_pay_total,
    sum(commission) as commission_total,
    sum(perf_bonus) as perf_bonus_total,
    sum(abs(deduction)) as deduction_abs,
    sum(overtime_hours) as overtime_total,
    sum(work_days) as work_days_total,
    sum(is_left) as left_cnt
from (
    select 'region' as dim_type, region as dim_value, employee_id, month, net_pay,
           commission, perf_bonus, deduction, overtime_hours, work_days, is_left
    from v_fact
    union all
    select 'office', office, employee_id, month, net_pay,
           commission, perf_bonus, deduction, overtime_hours, work_days, is_left
    from v_fact
    union all
    select 'position', position, employee_id, month, net_pay,
           commission, perf_bonus, deduction, overtime_hours, work_days, is_left
    from v_fact
) t
group by dim_type, dim_value, month;
