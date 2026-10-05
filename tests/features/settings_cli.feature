# language: zh-CN
功能: 用命令行改设置（votype settings set）
  用命令行改任何一项设置，Votype 都先检查所有打开着的服务。
  有一个服务检查失败，就什么都不保存，并写明是哪个服务。

  背景:
    假如 主、副语音识别服务和润色服务都在正常工作，润色服务提供模型 gpt-5.6-terra、gpt-5.6-luna、gpt-5.5
    而且 设置里三个服务都打开，润色模型是 gpt-5.6-terra

  场景: 换一个能用的副语音识别服务地址，检查通过后保存
    假如 另一个地址上有正常工作的语音识别服务
    当 用户运行 votype settings set secondary-asr <另一个地址>
    那么 命令成功
    而且 命令 votype settings show 显示 "secondary-asr = <另一个地址>"
    而且 另一个地址上的服务收到了一段 1 秒、16 kHz 的静音录音

  场景: 换成一个没有服务的地址，检查失败，什么都不保存
    当 用户运行 votype settings set secondary-asr <没有服务的地址>
    那么 命令失败，并提示 "secondary ASR service failed its check"
    而且 命令失败，并提示 "nothing was saved"
    而且 设置库没有变化

  场景: 只改润色模型，其他打开着的服务也会被检查
    假如 副语音识别服务停了
    当 用户运行 votype settings set polishing-model gpt-5.6-luna
    那么 命令失败，并提示 "secondary ASR service failed its check"
    而且 设置库没有变化

  场景: 关掉一个坏掉的服务，不需要它通过检查
    假如 副语音识别服务停了
    当 用户运行 votype settings set secondary-asr-state off
    那么 命令成功
    而且 命令 votype settings show 显示 "secondary-asr-state = off"

  场景: 检查润色服务时只列模型，不让它生成文字（不花额度）
    当 用户运行 votype settings set polishing-model gpt-5.5
    那么 命令成功
    而且 润色服务没有收到任何生成文字的请求

  场景: 还没有设置时改设置，提示先运行 votype setup
    假如 这个配置目录里还没有任何设置
    当 用户运行 votype settings set polish off
    那么 命令失败，并提示 "votype setup"
    而且 什么设置都没有保存
