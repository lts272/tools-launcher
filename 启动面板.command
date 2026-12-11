#!/bin/bash
# 双击本文件即可启动网管面板
cd "$HOME/tools-launcher" || exit 1
/bin/bash "$HOME/tools-launcher/start.sh"
echo ""
read -r -p "按回车键关闭本窗口（面板会继续在后台运行）..." _
