SELECT t.task_id AS task, t.project, t.title, t.status, t.parent, t.size, t.complexity,
       t.process, t.closed_ms, obs_day(t.closed_ms) AS closed_day
FROM task_closes t JOIN dash_tasks d ON d.task_id = t.task_id
ORDER BY t.task_id;
