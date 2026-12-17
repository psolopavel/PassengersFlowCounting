-- =====================================================================
-- Миграция: подготовка гибрида привилегированным рахувальником.
--
--   counters.count_after_check  — рахувальник считает гибрид только после того,
--                                 как день подготовил (разблокировал) подготовщик;
--   counters.can_prepare_hybrid — подготовщик: переключается между рахувальниками
--                                 с count_after_check и готовит им гибрид.
--   Оба флага одновременно = 1 быть не могут (проверяется в приложении).
--
--   counting_sessions.prepared_by      — кто из подготовщиков работал над днём;
--   counting_sessions.prep_time_sec    — время подготовщика (не входит в time_spent_sec);
--   counting_sessions.unlocked_at      — когда день разблокирован для рахувальника;
--   counting_sessions.count_started_at — когда рахувальник впервые изменил числа
--                                        после разблокировки (после этого заблокировать
--                                        день обратно уже нельзя);
--   counting_sessions.counted_by       — подготовщик, если день досчитал он сам
--                                        (NULL — посчитал владелец сессии counter_id).
--
-- Скрипт можно запускать повторно.
-- Запускать под пользователем с полным доступом к PassengersFlowCounting.
-- =====================================================================

USE PassengersFlowCounting;

-- counters.count_after_check --------------------------------------------------
SET @c := (SELECT COUNT(*) FROM information_schema.COLUMNS
           WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'counters'
             AND COLUMN_NAME = 'count_after_check');
SET @sql := IF(@c = 0,
    'ALTER TABLE `counters` ADD COLUMN `count_after_check` TINYINT(1) NOT NULL DEFAULT 0',
    'SELECT 1');
PREPARE s FROM @sql; EXECUTE s; DEALLOCATE PREPARE s;

-- counters.can_prepare_hybrid -------------------------------------------------
SET @c := (SELECT COUNT(*) FROM information_schema.COLUMNS
           WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'counters'
             AND COLUMN_NAME = 'can_prepare_hybrid');
SET @sql := IF(@c = 0,
    'ALTER TABLE `counters` ADD COLUMN `can_prepare_hybrid` TINYINT(1) NOT NULL DEFAULT 0 AFTER `count_after_check`',
    'SELECT 1');
PREPARE s FROM @sql; EXECUTE s; DEALLOCATE PREPARE s;

-- counting_sessions.prepared_by -----------------------------------------------
SET @c := (SELECT COUNT(*) FROM information_schema.COLUMNS
           WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'counting_sessions'
             AND COLUMN_NAME = 'prepared_by');
SET @sql := IF(@c = 0,
    'ALTER TABLE `counting_sessions` ADD COLUMN `prepared_by` BIGINT UNSIGNED NULL DEFAULT NULL AFTER `time_spent_sec`',
    'SELECT 1');
PREPARE s FROM @sql; EXECUTE s; DEALLOCATE PREPARE s;

-- counting_sessions.prep_time_sec ---------------------------------------------
SET @c := (SELECT COUNT(*) FROM information_schema.COLUMNS
           WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'counting_sessions'
             AND COLUMN_NAME = 'prep_time_sec');
SET @sql := IF(@c = 0,
    'ALTER TABLE `counting_sessions` ADD COLUMN `prep_time_sec` INT UNSIGNED NOT NULL DEFAULT 0 AFTER `prepared_by`',
    'SELECT 1');
PREPARE s FROM @sql; EXECUTE s; DEALLOCATE PREPARE s;

-- counting_sessions.unlocked_at -----------------------------------------------
SET @c := (SELECT COUNT(*) FROM information_schema.COLUMNS
           WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'counting_sessions'
             AND COLUMN_NAME = 'unlocked_at');
SET @sql := IF(@c = 0,
    'ALTER TABLE `counting_sessions` ADD COLUMN `unlocked_at` DATETIME NULL DEFAULT NULL AFTER `prep_time_sec`',
    'SELECT 1');
PREPARE s FROM @sql; EXECUTE s; DEALLOCATE PREPARE s;

-- counting_sessions.count_started_at ------------------------------------------
SET @c := (SELECT COUNT(*) FROM information_schema.COLUMNS
           WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'counting_sessions'
             AND COLUMN_NAME = 'count_started_at');
SET @sql := IF(@c = 0,
    'ALTER TABLE `counting_sessions` ADD COLUMN `count_started_at` DATETIME NULL DEFAULT NULL AFTER `unlocked_at`',
    'SELECT 1');
PREPARE s FROM @sql; EXECUTE s; DEALLOCATE PREPARE s;

-- counting_sessions.counted_by ------------------------------------------------
SET @c := (SELECT COUNT(*) FROM information_schema.COLUMNS
           WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'counting_sessions'
             AND COLUMN_NAME = 'counted_by');
SET @sql := IF(@c = 0,
    'ALTER TABLE `counting_sessions` ADD COLUMN `counted_by` BIGINT UNSIGNED NULL DEFAULT NULL AFTER `count_started_at`',
    'SELECT 1');
PREPARE s FROM @sql; EXECUTE s; DEALLOCATE PREPARE s;

-- FK: удаление пользователя не удаляет сессию, только обнуляет ссылку ----------
SET @c := (SELECT COUNT(*) FROM information_schema.TABLE_CONSTRAINTS
           WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'counting_sessions'
             AND CONSTRAINT_NAME = 'fk_cs_prepared_by');
SET @sql := IF(@c = 0,
    'ALTER TABLE `counting_sessions` ADD CONSTRAINT `fk_cs_prepared_by`
        FOREIGN KEY (`prepared_by`) REFERENCES `users` (`id`)
        ON DELETE SET NULL ON UPDATE CASCADE',
    'SELECT 1');
PREPARE s FROM @sql; EXECUTE s; DEALLOCATE PREPARE s;

SET @c := (SELECT COUNT(*) FROM information_schema.TABLE_CONSTRAINTS
           WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'counting_sessions'
             AND CONSTRAINT_NAME = 'fk_cs_counted_by');
SET @sql := IF(@c = 0,
    'ALTER TABLE `counting_sessions` ADD CONSTRAINT `fk_cs_counted_by`
        FOREIGN KEY (`counted_by`) REFERENCES `users` (`id`)
        ON DELETE SET NULL ON UPDATE CASCADE',
    'SELECT 1');
PREPARE s FROM @sql; EXECUTE s; DEALLOCATE PREPARE s;
