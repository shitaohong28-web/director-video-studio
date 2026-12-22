# 源码导出检查

导出工具只在本机生成无开发历史的源码副本，不创建远程仓库，也不会推送文件。

1. 在独立目录存放素材、任务、反馈、运行时和本机配置。确认待导出文件只有项目代码、通用模板、方法摘要和合成测试。检查第三方组件与公开范围。
2. 从工作树根目录执行以下命令。目标目录必须在工作树外且尚不存在。需要检查特定私有标记时，可在当前进程设置 `VIDEO_DIRECTOR_PRIVATE_MARKERS`，用 `|` 分隔多个标记。
3. 要求导出状态为 `SCAN_PASS_PENDING_RELEASE_REVIEW`，且复核返回的 `findings` 为空。复核应在初始化 Git 之前完成。

```sh
python -B tools/export_studio.py --out ../director-export
python -B tools/export_studio.py --verify ../director-export
cd ../director-export
python -B tools/install_studio.py
python -B tools/public_smoke.py
python -B -m unittest discover -s tools -v
python -B tools/export_studio.py --verify .
```

公开副本使用 `review-only-pilot` 作为受保护试剪目录标识，保留相应的禁止自动修订行为，不携带原工作区目录名称。开发环境专用的实验入口和本机验收脚本不随副本导出。公开知识说明省去私有迁移文档位置。

人工检查 `EXPORT_MANIFEST.json` 的文件列表、示例数据和授权范围。清单只保留在本机，默认由 `.gitignore` 排除。模式扫描无法判断全部语义和权属。只有经本人授权的内容才能公开。使用独立的干净仓库和新历史，核实暂存区与清单逐一匹配。不要推送开发分支、历史提交或任务目录。
