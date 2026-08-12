# astrbot\_plugin\_hsearch

AstrBot框架插件，可以以图搜视频。

## 概述

`astrbot_plugin_search` 可以以图片调用 avscan 识图 API，返回匹配视频编号、相似度、跳转链接和匹配截图 使用`/hs识别` 指令调用插件功能

## 仓库地址

[https://github.com/exneverbur/astrbot_plugin_search](https://github.com/exneverbur/astrbot_plugin_search)


## 警告

使用了网站的 [avscan.cc](https://avscan.cc/)接口。本插件仅调用接口上传用户的图片并返回结果, 不对内容可信度负责, 请不要相信任何来路不明的信息。

## 配置说明

| 配置项 | 说明 | 默认 |
| --- | --- | --- |
| `api_url` | 识图 API 地址 | `https://avscan.cc/search` |
| `merge_forward` | 结果合并转发 | `true` |
| `render_image` | 结果转为一张图片 | `false` |
| `blur_match_image` | 匹配截图高斯模糊 | `false` |
| `blur_radius` | 高斯模糊值，越高越模糊 | `15.0` |

## 说明

- 匹配截图自动通过 `{api 域名}/thumb/{车牌号}/{图片名}.webp` 下载，下载使用并发协程加速。
- 图片写入插件目录下的 `hsearch_data/`，发送后延迟清理，不会进行缓存。
- 合并转发可能仅在QQ平台支持。
- 结果转图片依赖 Pillow，插件首次加载时会自动安装。
