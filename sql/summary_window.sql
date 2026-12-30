-- =====================================================================
-- Окно подсчёта дня в counting_daily_summary: местное время, не unix.
--   start_time / end_time — TIME, по умолчанию 05:00–23:00.
--   Пока у всех строк стоят эти значения. API выручки отдаёт день,
--   только если выбранный from/to пересекается с этим окном.
--
-- Если уже добавляли start_utc / end_utc (unix), сначала выполните
-- команды из комментария в конце файла.
-- =====================================================================

USE PassengersFlowCounting;

-- 1) start_time --------------------------------------------------------------
SET @c := (SELECT COUNT(*) FROM information_schema.COLUMNS
           WHERE TABLE_SCHEMA = DATABASE()
             AND TABLE_NAME = 'counting_daily_summary'
             AND COLUMN_NAME = 'start_time');
SET @sql := IF(@c = 0,
    'ALTER TABLE counting_daily_summary ADD COLUMN start_time TIME NOT NULL DEFAULT ''05:00:00'' AFTER count_day',
    'SELECT 1');
PREPARE s FROM @sql; EXECUTE s; DEALLOCATE PREPARE s;

-- 2) end_time ----------------------------------------------------------------
SET @c := (SELECT COUNT(*) FROM information_schema.COLUMNS
           WHERE TABLE_SCHEMA = DATABASE()
             AND TABLE_NAME = 'counting_daily_summary'
             AND COLUMN_NAME = 'end_time');
SET @sql := IF(@c = 0,
    'ALTER TABLE counting_daily_summary ADD COLUMN end_time TIME NOT NULL DEFAULT ''23:00:00'' AFTER start_time',
    'SELECT 1');
PREPARE s FROM @sql; EXECUTE s; DEALLOCATE PREPARE s;

-- 3) Пока у всех одно окно ---------------------------------------------------
UPDATE `counting_daily_summary`
SET `start_time` = '05:00:00',
    `end_time` = '23:00:00',
    `computed_at` = `computed_at`;

-- Если в таблице ещё висят unix-колонки start_utc / end_utc:
-- ALTER TABLE counting_daily_summary DROP COLUMN start_utc, DROP COLUMN end_utc;
