-- 9 项指标：一次算完，统一摊成 (metric_id, dim_type, dim_value, month, value, prev_value, delta)
--
-- 核心是 LAG 窗口函数：按 (维度类型, 维度值) 分区、按月份排序取上一期，
-- 环比与结构占比变动都在这里一次算清，Python 侧只做阈值判定，不再碰业务数值。
--
-- {standard_work_days} 由 config/metrics.yaml 的 params 注入（默认 21.75）。
create or replace view v_metric as
with base as (
    select
        d.dim_type,
        d.dim_value,
        d.month,
        d.headcount,
        d.net_pay_total,
        d.net_pay_total / nullif(d.headcount, 0) as avg_pay,
        d.commission_total / nullif(d.net_pay_total, 0) as comm_share,
        d.perf_bonus_total / nullif(d.net_pay_total, 0) as perf_share,
        d.deduction_abs / nullif(d.net_pay_total, 0) as ded_share,
        d.overtime_total / nullif(d.headcount, 0) as ot_per_head,
        d.work_days_total / nullif(d.headcount * {standard_work_days}, 0) as attend_rate,
        d.left_cnt,
        d.net_pay_total / nullif(t.company_net_total, 0) as cost_share
    from v_dim_month d
    join v_month_total t using (month)
),
lagged as (
    select
        *,
        lag(net_pay_total) over w as p_net_pay_total,
        lag(avg_pay)        over w as p_avg_pay,
        lag(comm_share)     over w as p_comm_share,
        lag(perf_share)     over w as p_perf_share,
        lag(ded_share)      over w as p_ded_share,
        lag(ot_per_head)    over w as p_ot_per_head,
        lag(attend_rate)    over w as p_attend_rate,
        lag(left_cnt)       over w as p_left_cnt,
        lag(cost_share)     over w as p_cost_share,

        -- 季度节律：绩效每季度发一次，单月环比会把"发季度奖"误报成成本失控。
        -- 统一用"同季度位次对齐"（滞后 3 个月）：3 月对去年 12 月、4 月对 1 月，
        -- 相邻两个季度月正好相隔 3 个月，季度脉冲被对齐掉，剩下的才是真实变化。
        lag(net_pay_total, 3) over w as p3_net_pay_total,
        lag(avg_pay, 3)       over w as p3_avg_pay,
        lag(perf_share, 3)    over w as p3_perf_share
    from base
    window w as (partition by dim_type, dim_value order by month)
)
select 'M01' as metric_id, dim_type, dim_value, month, headcount,
       net_pay_total as value, p3_net_pay_total as prev_value,
       (net_pay_total - p3_net_pay_total) / nullif(abs(p3_net_pay_total), 0) * 100 as delta,
       (net_pay_total - p3_net_pay_total) as impact_amount
from lagged
union all
select 'M02', dim_type, dim_value, month, headcount, avg_pay, p3_avg_pay,
       (avg_pay - p3_avg_pay) / nullif(abs(p3_avg_pay), 0) * 100,
       cast(null as double)
from lagged
union all
select 'M03', dim_type, dim_value, month, headcount, comm_share * 100, p_comm_share * 100,
       (comm_share - p_comm_share) * 100,
       (comm_share - p_comm_share) * net_pay_total
from lagged
union all
select 'M04', dim_type, dim_value, month, headcount, perf_share * 100, p3_perf_share * 100,
       (perf_share - p3_perf_share) * 100,
       (perf_share - p3_perf_share) * net_pay_total
from lagged
union all
select 'M05', dim_type, dim_value, month, headcount, ded_share * 100, p_ded_share * 100,
       (ded_share - p_ded_share) * 100,
       (ded_share - p_ded_share) * net_pay_total
from lagged
union all
select 'M06', dim_type, dim_value, month, headcount, ot_per_head, p_ot_per_head,
       (ot_per_head - p_ot_per_head) / nullif(abs(p_ot_per_head), 0) * 100,
       cast(null as double)
from lagged
union all
select 'M07', dim_type, dim_value, month, headcount, attend_rate * 100, p_attend_rate * 100,
       (attend_rate - p_attend_rate) * 100,
       cast(null as double)
from lagged
union all
select 'M08', dim_type, dim_value, month, headcount, left_cnt, p_left_cnt,
       (left_cnt - p_left_cnt) / nullif(abs(p_left_cnt), 0) * 100,
       cast(null as double)
from lagged
union all
select 'M09', dim_type, dim_value, month, headcount, cost_share * 100, p_cost_share * 100,
       (cost_share - p_cost_share) * 100,
       (cost_share - p_cost_share) * t2.company_net_total
from lagged
join v_month_total t2 using (month);
