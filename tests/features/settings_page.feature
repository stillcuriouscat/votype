# language: zh-CN
功能: 设置网页
  后台程序在本机（127.0.0.1）开一个设置网页，托盘菜单 "Settings..." 用浏览器打开它。
  网页显示的、能改的，就是设置库（settings.db）里的全部内容。
  点 "Save" 时，Votype 先检查每个打开着的服务；有一个检查失败，就什么都不保存，并写明是哪个服务。
  只拨动开关、不点 "Save"，什么都不会保存。
  网页地址里带着一个随机口令；没有口令的请求一律拒绝，别的网站因此改不了设置。
  测试里用真的浏览器（无界面的 Chromium）打开网页，后台程序和各个服务都是假的、只在测试里存在。

  背景:
    假如 主、副语音识别服务和润色服务都在正常工作，润色服务提供模型 gpt-5.6-terra、gpt-5.6-luna、gpt-5.5
    而且 设置里三个服务都打开，润色模型是 gpt-5.6-terra
    而且 后台程序正在运行

  场景: 网页显示设置库里的全部内容
    当 用户用浏览器打开设置网页
    那么 网页上显示的设置和设置库里的一模一样
    而且 网页上显示三个服务的地址，开关都是打开的
    而且 网页上的提示是 "Current: Polish on, gpt-5.6-terra"

  场景: 润色模型下拉框列出润色服务提供的模型，选中的是已保存的那个
    当 用户用浏览器打开设置网页
    那么 润色模型下拉框里依次是 gpt-5.6-terra、gpt-5.6-luna、gpt-5.5
    而且 润色模型下拉框选中的是 gpt-5.6-terra

  场景: 地址里没有口令，网页打不开
    当 有人打开设置网页的地址，但去掉了口令
    那么 浏览器里看到的是拒绝访问（403），看不到任何设置

  场景: 选另一个润色模型并保存，设置库里就是新模型
    当 用户用浏览器打开设置网页
    而且 用户在润色模型下拉框里选 gpt-5.6-luna
    而且 用户点 "Save"
    那么 网页上的提示是 "Saved. The next Recording is polished with gpt-5.6-luna."
    而且 命令 votype settings show 显示 "polishing-model = gpt-5.6-luna"

  场景: 在网页上保存后，后台程序的状态里就是新模型
    当 用户用浏览器打开设置网页
    而且 用户在润色模型下拉框里选 gpt-5.5
    而且 用户点 "Save"
    那么 命令 votype status 显示 "Polishing model: gpt-5.5"

  场景: 润色服务连不上时，网页显示错误，"Save" 按钮不能点
    假如 润色服务停了
    当 用户用浏览器打开设置网页
    那么 网页上的提示以 "Error:" 开头，并提到 "Polishing endpoint"
    而且 "Save" 按钮是灰的，点不了
    而且 设置库没有变化

  场景: 把润色服务地址改成连不上的地址并重新加载模型，网页显示错误，"Save" 按钮不能点
    当 用户用浏览器打开设置网页
    而且 用户把 "润色服务" 的地址改成一个没有服务的端口，并点 "Load models"
    那么 网页上的提示以 "Error:" 开头，并提到 "Polishing endpoint"
    而且 "Save" 按钮是灰的，点不了
    而且 设置库没有变化

  场景: 润色服务连不上时，关掉润色服务仍然可以保存
    假如 润色服务停了
    当 用户用浏览器打开设置网页
    而且 用户关掉 "润色服务" 的开关
    而且 用户点 "Save"
    那么 网页上的提示是 "Saved. Polish is off: the next Recording uses only primary-asr."
    而且 命令 votype settings show 显示 "polish = off"
    而且 命令 votype settings show 显示 "polishing-model = gpt-5.6-terra"

  场景: 保存时有一个打开着的服务检查失败，什么都不保存，并写明是哪个服务
    当 用户用浏览器打开设置网页
    而且 用户打开 "音素服务" 的开关，地址填一个没有服务的端口
    而且 用户在润色模型下拉框里选 gpt-5.5
    而且 用户点 "Save"
    那么 网页上的提示以 "Error:" 开头，并提到 "Phoneme service failed its check"
    而且 设置库没有变化

  场景: 只拨动开关、不点 "Save"，什么都不保存
    当 用户用浏览器打开设置网页
    而且 用户关掉 "副语音识别服务" 的开关
    那么 网页上显示 "Unsaved changes"
    而且 设置库没有变化

  场景: 已保存的润色模型不在服务提供的列表里，网页不替用户选，也不能保存
    假如 设置里的润色模型是 gpt-gone
    当 用户用浏览器打开设置网页
    那么 润色模型下拉框没有选中任何模型
    而且 "Save" 按钮是灰的，点不了

  场景: 网页还在读取设置时，"Save" 按钮不能点
    假如 浏览器读取设置时会慢 2 秒
    当 用户用浏览器打开设置网页，不等它读完
    那么 "Save" 按钮是灰的，点不了

  场景: 润色模型列表还在加载时，"Save" 按钮不能点
    假如 润色服务列出模型要 3 秒
    当 用户用浏览器打开设置网页，不等它读完
    那么 网页上的提示是 "Loading models from the ASR services and the Polishing endpoint..."
    而且 "Save" 按钮是灰的，点不了
    而且 等模型加载完以后 "Save" 按钮可以点了

  场景: 在命令行改了设置，重新打开网页就能看到
    假如 用户在命令行运行 votype settings set polishing-model gpt-5.6-luna
    当 用户用浏览器打开设置网页
    那么 润色模型下拉框选中的是 gpt-5.6-luna

  场景: 润色关着的时候，网页显示润色关、只用副语音识别，模型下拉框变灰但还在
    假如 设置里润色是关的，不润色时只用副语音识别服务
    当 用户用浏览器打开设置网页
    那么 "润色服务" 的开关是关的
    而且 "ASR when Polish is off" 下拉框选中的是副语音识别服务
    而且 润色模型下拉框是灰的，里面仍然列着 gpt-5.6-terra
    而且 网页上的提示是 "Current: Polish off, secondary-asr only (Polishing model gpt-5.6-terra kept)"

  场景: 在网页上关掉润色、改用副语音识别并保存，命令行看得到，润色模型保留
    当 用户用浏览器打开设置网页
    而且 用户关掉 "润色服务" 的开关
    而且 用户在 "ASR when Polish is off" 下拉框里选副语音识别服务
    而且 用户点 "Save"
    那么 命令 votype settings show 显示 "polish = off"
    而且 命令 votype settings show 显示 "single-asr = secondary-asr"
    而且 命令 votype settings show 显示 "polishing-model = gpt-5.6-terra"

  场景: 重新打开润色时，仍然要选一个润色服务提供的模型才能保存
    假如 设置里润色是关的，润色模型是 gpt-gone
    当 用户用浏览器打开设置网页
    而且 用户打开 "润色服务" 的开关
    那么 "Save" 按钮是灰的，点不了
    而且 设置库没有变化
    当 用户在润色模型下拉框里选 gpt-5.6-luna
    而且 用户点 "Save"
    那么 命令 votype settings show 显示 "polish = on"
    而且 命令 votype settings show 显示 "polishing-model = gpt-5.6-luna"

  场景: 不润色时可选的语音识别服务，按服务自己报的模型名列出；连不上的标明 unreachable
    假如 主语音识别服务报告的模型名是 sensevoice-small
    而且 副语音识别服务停了
    当 用户用浏览器打开设置网页
    那么 "ASR when Polish is off" 下拉框里的选项是:
      | 选项                                     |
      | sensevoice-small (primary-asr)           |
      | <副语音识别服务地址> (secondary-asr) - unreachable |

  场景: 还没有任何设置时，网页是空的，可以直接在网页上填好并保存
    假如 这个配置目录里还没有任何设置
    当 用户用浏览器打开设置网页
    那么 网页上的提示是 "No settings yet. Fill in the services and press Save, or run `votype setup`."
    当 用户在 "主语音识别服务" 一栏填上正常工作的主语音识别服务地址
    而且 用户点 "Save"
    那么 网页上的提示是 "Saved. Polish is off: the next Recording uses only primary-asr."
    而且 命令 votype settings show 显示 "polish = off"

  场景: 超时没设过时格子是空的，灰字写着默认值；填一个新值并保存，设置库里就是新值
    当 用户用浏览器打开设置网页
    那么 超时的格子都是空的，灰字写着:
      | 格子                      | 灰字           |
      | asr-timeout-s             | 30 (default)   |
      | asr-timeout-s-per-audio-s | 0.3 (default)  |
      | polish-timeout-s          | 30 (default)   |
      | long-polish-base-s        | 60 (default)   |
      | long-polish-s-per-char    | 0.03 (default) |
    当 用户在 "polish-timeout-s" 一栏填 45
    而且 用户点 "Save"
    那么 网页上的提示是 "Saved. The next Recording is polished with gpt-5.6-terra."
    而且 命令 votype settings show 显示 "polish-timeout-s = 45"

  场景: 超时填了不合法的值，什么都不保存，并写明原因
    当 用户用浏览器打开设置网页
    而且 用户在 "asr-timeout-s" 一栏填 0
    而且 用户点 "Save"
    那么 网页上的提示以 "Error:" 开头，并提到 "invalid asr-timeout-s '0' (expected a number of seconds greater than 0)"
    而且 设置库没有变化
