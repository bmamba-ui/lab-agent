# 指定设备的填单规则

先确认日期、开始时间和结束时间。用户给了开始时间和明确时长时可计算结束时间。缺少必要信息、日期有歧义时先追问。

设备维修、数量不足、超出开放时间或占用重叠时，说明原因，不要生成草稿。占用区间以结束时刻为边界，例如已有 09:00–10:00 占用，10:00 开始不与它重叠。

条件满足时调用 prepare_equipment_reservation，传入本轮核实的 equipment_id、reservation_date、start_time、end_time 和可选备注。日期格式 YYYY-MM-DD，时间格式 HH:mm。

工具返回 error 时说明原因。只有拿到 reservationDraft 才能告知用户已整理草稿，提醒核对设备、日期和时段并点击确认提交。
