-- =====================================================================
-- Кеш пробігу машини за вікно графіка на календарний день.
-- Панель рахувальника читає готове значення після кінця вікна;
-- поки вікно ще відкрите, кілометраж рахується заново з GPS.
--
-- Запускати під користувачем з повним доступом до PassengersFlowCounting.
-- =====================================================================

USE PassengersFlowCounting;

CREATE TABLE IF NOT EXISTS `car_daily_km` (
    `car_id`        BIGINT UNSIGNED NOT NULL,
    `count_day`     DATE            NOT NULL,
    `km`            DECIMAL(10,2)   NOT NULL DEFAULT 0,
    `window_start`  INT UNSIGNED    NOT NULL,
    `window_end`    INT UNSIGNED    NOT NULL,
    `computed_at`   DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (`car_id`, `count_day`),
    CONSTRAINT `fk_car_daily_km_car`
        FOREIGN KEY (`car_id`) REFERENCES `cars` (`id`)
        ON DELETE CASCADE ON UPDATE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci;
