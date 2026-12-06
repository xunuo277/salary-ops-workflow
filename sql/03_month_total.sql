-- 全公司月度合计：用于计算某维度实发占全公司的比重（M09 结构占比）
create or replace view v_month_total as
select
    month,
    sum(net_pay) as company_net_total
from v_fact
group by month;
