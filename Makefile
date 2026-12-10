# ============================================================================
# AmiyaBot-Stellar 常用命令
#
#   make up       构建 + 启动 + 顺手清理（日常部署用这条）
#   make up PROXY=http://host.docker.internal:7890   同上，构建期走本机代理
#   make build    只构建，同样顺手清理
#   make prune    不构建，只清理
#   make logs     跟日志
#   make restart  改完 config.yaml 后重启
#   make down     停止（命名卷保留日志与资源）
#   make clean    深度清理：悬空镜像 + 全部构建缓存（下次构建会变慢）
#   make df       看磁盘占用
#   make deploy   发布到线上：push + 远端 git 拉取 + 重建 + 自检
#
# 为什么要清理：每次构建都会生成新的 amiya-bot-stellar:latest，旧镜像失去 tag
# 变成 <none>，BuildKit 缓存也随构建次数增长。docker compose 没有构建后钩子，
# 所以用 make 把清理串在构建后面；直接手敲 docker compose up -d --build 不会清理。
# ============================================================================

# 构建缓存上限。--keep-storage 按最近使用保留，依赖层仍在缓存里，
# 下次构建照样命中，不会退化成全量重装 pip 依赖。
CACHE_KEEP := 5GB

# 构建期出网代理。本机开了代理时用它给 pip 加速：
#   make up PROXY=http://host.docker.internal:7890
# 必须写 host.docker.internal——构建容器里的 127.0.0.1 指向容器自己。
# 留空则完全沿用原行为（直连 / PIP_INDEX_URL 国内镜像）。
PROXY ?=
NO_PROXY_LIST := localhost,127.0.0.1
PROXY_ARGS = $(if $(PROXY),--build-arg HTTP_PROXY=$(PROXY) --build-arg HTTPS_PROXY=$(PROXY) --build-arg http_proxy=$(PROXY) --build-arg https_proxy=$(PROXY) --build-arg NO_PROXY=$(NO_PROXY_LIST))

PRUNE = docker image prune -f | tail -1; \
        docker builder prune -f --keep-storage $(CACHE_KEEP) | tail -1

.PHONY: up build prune logs restart down clean df deploy

up:
	docker compose build $(PROXY_ARGS)
	docker compose up -d
	@$(PRUNE)

build:
	docker compose build $(PROXY_ARGS) $(ARGS)
	@$(PRUNE)

prune:
	@$(PRUNE)

logs:
	docker compose logs -f stellar

restart:
	docker compose restart stellar

down:
	docker compose down

# 发布到线上（服务器目录是 git 检出，不是本机镜像）：push → 远端 pull → 重建 → 自检
deploy:
	./scripts/deploy.sh

clean:
	docker image prune -f
	docker builder prune -f

df:
	docker system df
