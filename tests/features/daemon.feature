# language: zh-CN
功能: 还没设置时按 Super+R
  刚装好、还没运行 votype setup 时，后台程序照样启动。
  这时按 Super+R，只弹一条通知，提醒先运行 votype setup，不录音。

  场景: 没有设置时按 Super+R，只收到一条提醒，不录音
    假如 这个配置目录里还没有任何设置
    而且 后台程序正在运行
    当 用户按 Super+R
    那么 用户收到一条通知 "Votype is not set up: run `votype setup` first."
    而且 没有开始录音，也没有留下录音文件
    而且 后台程序的状态仍然是空闲
