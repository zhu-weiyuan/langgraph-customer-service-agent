# frontend/：Vue 3 + Vite 前端

当前前端运行在 http://localhost:5173/，后端 FastAPI 运行在 http://localhost:7860/。Vite 将 /api/* 请求代理到后端。

## 启动和构建

    cd frontend
    npm install
    npm run dev
    npm run build

## 学习顺序

1. src/App.vue：主页面组合。
2. src/stores/chat.ts：消息、会话、SSE 流式和刷新恢复。
3. src/api/client.ts：API 类型、请求封装和 SSE 解析。
4. src/components/MessageList.vue、ChatInput.vue、VoiceInput.vue：文字与语音聊天交互。
5. src/components/SessionSidebar.vue：会话列表和切换。
6. src/components/AnalyticsPanel.vue、MemoryPanel.vue：观测和长期记忆。
7. src/styles.css、vite.config.ts：样式和代理/构建配置。

旧的 7860 页面已经归档到 archive/，当前不要把 templates/ 或 static/ 当作 Vue 主前端。

## 语音入口

`VoiceInput.vue` 将麦克风录音重采样为 16 kHz PCM16，通过 `/api/voice/ws/{session_id}` 发送；服务端完成 VAD/ASR、LangGraph、RAG、持久化、TTS 后返回文本和带显式 `format` 的音频。点击结束录音会发送 `flush`，作为明确的话语边界，不需要为了等待 VAD 静音而持续占用麦克风。

- 需要先通过文字消息创建并持久化当前会话，语音 WebSocket 会校验 JWT 与会话归属，未归属会话会被拒绝。
- 本地开发环境可通过 Vite 的 `/api` WebSocket 代理访问；生产环境通常需要 HTTPS 才能使用麦克风。
- 当前浏览器为了兼容性使用 `ScriptProcessorNode`；生产长期方案应迁移到 `AudioWorklet`，并完成兼容回退验证。
- 目前开发连接把短期 access token 放在 WebSocket 查询参数中，便于浏览器连接；生产环境应改用同源 HttpOnly Cookie、WebSocket 子协议或首帧鉴权，并保证代理访问日志脱敏。
- FunASR、CosyVoice 或 Edge TTS 是否真实可用取决于后端部署配置。若后端降级为 mock，不应把语音结果当作生产 ASR/TTS 验收；生产验收还需覆盖热词、噪声、音质、延迟、打断、租户隔离和供应商故障回退。
