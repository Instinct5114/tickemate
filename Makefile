.PHONY: help install init-db build-kb demo test lint api ui mcp docker clean

help:            ## 显示所有命令
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  \033[36m%-12s\033[0m %s\n", $$1, $$2}'

install:         ## 安装完整依赖
	pip install -r requirements-full.txt -r requirements-dev.txt

init-db:         ## 建库并灌种子数据
	python scripts/init_db.py

build-kb:        ## 重建知识库索引
	python scripts/build_kb.py

demo:            ## 跑教学示例（学 LangGraph 用）
	python demo_min.py

run:             ## 命令行跑通一条工单
	python -m src.graph

api:             ## 起后端服务
	uvicorn src.api:app --reload --port 8000

ui:              ## 起 Streamlit 控制台
	streamlit run ui/app.py

mcp:             ## 起 MCP Server（stdio）
	python -m src.mcp_server

test:            ## 跑测试（离线模式，不花钱）
	python -m pytest -q

lint:            ## 静态检查
	ruff check src tests scripts

docker:          ## 一键起后端 + 界面
	docker compose up --build

clean:           ## 清理缓存与本地数据
	rm -rf logs data/chroma data/ticket.db .pytest_cache
	find . -name __pycache__ -type d -exec rm -rf {} +
