@echo off
chcp 65001 >nul
title 家庭影院服务
cd /d "%~dp0"

REM =====================================================
REM  配置都在 config.json 里改，本文件不用动
REM    root      片库目录
REM    port      端口
REM    dandanplay.appId / appSecret   弹幕自动匹配用
REM =====================================================

python "%~dp0server.py"

if errorlevel 1 (
    echo.
    echo 启动失败。常见原因：
    echo   1. 没装 Python，或者装的时候没勾 Add to PATH
    echo   2. config.json 里的 root 目录不存在
    echo.
)
pause
