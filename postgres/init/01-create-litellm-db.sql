-- LiteLLM 使用独立的数据库存放请求日志、花费统计与用户身份,
-- 与 Open WebUI 的数据隔离(两者共用同一个 Postgres 实例)。
--
-- Postgres 官方镜像只会按 POSTGRES_DB 创建一个库,所以第二个库
-- 必须在这里显式创建 —— 否则 litellm 启动时连不上自己的库。
--
-- /docker-entrypoint-initdb.d/ 下的脚本仅在【数据目录为空】时执行一次,
-- 已有数据的部署不受影响,重复启动也不会重跑。
CREATE DATABASE litellm;
