import asyncio
from aiohttp import web
from config.logger import setup_logging
from core.api.ota_handler import OTAHandler
from core.api.vision_handler import VisionHandler
from core.api.admin_handler import AdminHandler
from core.api.hg_bridge import HgBridge

TAG = __name__


class SimpleHttpServer:
    def __init__(self, config: dict):
        self.config = config
        self.logger = setup_logging()
        self.ota_handler = OTAHandler(config)
        self.vision_handler = VisionHandler(config)
        # Fairy 控制台（Web 管理界面，挂在 /admin）
        try:
            self.admin_handler = AdminHandler(config, self.logger)
        except Exception as e:
            self.admin_handler = None
            self.logger.bind(tag=TAG).warning(
                f"Fairy 控制台初始化失败（不影响其他接口）: {e}")
        try:
            from core.api.cam_hub import CamHub

            self.cam_hub = CamHub(config, self.logger)
        except Exception as e:
            self.cam_hub = None
            self.logger.bind(tag=TAG).warning(f"CamS3 hub init failed ({type(e).__name__})")
        # headphone-girl bridge for Hermes (disabled until a token is set)
        try:
            self.hg_bridge = HgBridge(config, self.logger, cam_hub=self.cam_hub)
        except Exception as e:
            self.hg_bridge = None
            self.logger.bind(tag=TAG).warning(f"hg bridge init failed: {e}")

    def _get_websocket_url(self, local_ip: str, port: int) -> str:
        """获取websocket地址

        Args:
            local_ip: 本地IP地址
            port: 端口号

        Returns:
            str: websocket地址
        """
        server_config = self.config["server"]
        websocket_config = server_config.get("websocket")

        if websocket_config and "你" not in websocket_config:
            return websocket_config
        else:
            return f"ws://{local_ip}:{port}/xiaozhi/v1/"

    async def start(self):
        try:
            server_config = self.config["server"]
            read_config_from_api = self.config.get("read_config_from_api", False)
            host = server_config.get("ip", "0.0.0.0")
            port = int(server_config.get("http_port", 8003))

            if port:
                app = web.Application()

                if not read_config_from_api:
                    # 如果没有开启智控台，只是单模块运行，就需要再添加简单OTA接口，用于下发websocket接口
                    app.add_routes(
                        [
                            web.get("/xiaozhi/ota/", self.ota_handler.handle_get),
                            web.post("/xiaozhi/ota/", self.ota_handler.handle_post),
                            web.options(
                                "/xiaozhi/ota/", self.ota_handler.handle_options
                            ),
                            # headphone-girl: key as a path segment
                            web.get("/xiaozhi/ota/{key}/", self.ota_handler.handle_get),
                            web.post("/xiaozhi/ota/{key}/", self.ota_handler.handle_post),
                            # 下载接口，仅提供 data/bin/*.bin 下载
                            web.get(
                                "/xiaozhi/ota/download/{filename}",
                                self.ota_handler.handle_download,
                            ),
                            web.options(
                                "/xiaozhi/ota/download/{filename}",
                                self.ota_handler.handle_options,
                            ),
                        ]
                    )
                # 添加路由
                app.add_routes(
                    [
                        web.get("/mcp/vision/explain", self.vision_handler.handle_get),
                        web.post(
                            "/mcp/vision/explain", self.vision_handler.handle_post
                        ),
                        web.options(
                            "/mcp/vision/explain", self.vision_handler.handle_options
                        ),
                    ]
                )

                # 运行服务
                # Fairy 控制台（/admin）—— 默认只允许本机访问
                if self.admin_handler is not None:
                    self.admin_handler.register(app)
                if self.hg_bridge is not None:
                    self.hg_bridge.register(app)
                if self.cam_hub is not None:
                    self.cam_hub.register(
                        app, authorize_local=(self.hg_bridge._authorized if self.hg_bridge else None)
                    )

                runner = web.AppRunner(app)
                await runner.setup()
                site = web.TCPSite(runner, host, port)
                await site.start()

                # 保持服务运行
                while True:
                    await asyncio.sleep(3600)  # 每隔 1 小时检查一次
        except Exception as e:
            self.logger.bind(tag=TAG).error(f"HTTP服务器启动失败: {e}")
            import traceback

            self.logger.bind(tag=TAG).error(f"错误堆栈: {traceback.format_exc()}")
            raise
