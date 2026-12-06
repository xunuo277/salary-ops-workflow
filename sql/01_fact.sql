-- 明细宽表：薪酬 + 组织维度 + 考勤 + 当月是否离职
-- 上游已完成清洗，这里只做关联，不再兜底脏数据：口径干净是清洗层的责任。
create or replace view v_fact as
select
    p.employee_id,
    p.month,
    e.region,
    e.office,
    e.position,
    p.base_salary,
    p.commission,
    p.perf_bonus,
    p.deduction,
    p.net_pay,
    coalesce(a.work_days, 0) as work_days,
    coalesce(a.overtime_hours, 0) as overtime_hours,
    case
        when length(e.leave_date) >= 7 and substr(e.leave_date, 1, 7) = p.month then 1
        else 0
    end as is_left
from payroll p
join hr_employee e on e.employee_id = p.employee_id
left join attendance a on a.employee_id = p.employee_id and a.month = p.month;
