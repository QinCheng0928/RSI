# 独立港口多车控制环境

本问题包接入现有 `evolution` 框架：模型生成 `algorithm.py`，测试器生成合法的起终点场景，执行器在真实 OS 沙箱中运行算法，再由固定规则检查正确性、LLM 分析行为并选择下一代。

运行时不读取、不导入、不链接原来的 `port_sim`。地图、车型和道路空间构建代码已复制到本目录；原目录可以单独移动。`data/source_manifest.json` 记录迁移来源的 SHA-256，运行不使用其原路径。

## 运行

在 `LLM` 根目录、已安装项目依赖的 Python 3.8 环境中执行：

```bash
cd /home/qincheng/LLM
source /home/qincheng/venv/airsim/bin/activate

# 验证地图、版本指纹和 bubblewrap/prlimit 执行隔离，不调用模型
python -m problems.port_route_planning.cli --check

# 基线算法运行所有固定场景，输出完整动作、轨迹、事件和指标
python -m problems.port_route_planning.cli

# 单独运行指定场景，可替换成框架生成的 algorithm.py
python -m problems.port_route_planning.cli \
  --scenario problems/port_route_planning/scenarios/single_straight.json \
  --algorithm /path/to/algorithm.py \
  --output runtime_data/port_single.json

# 单元、场景合法性、真实沙箱和控制执行回归测试
python -m unittest problems.port_route_planning.test_environment -v
```

基线评测只要有一个场景未通过，退出码就是 1；这表示候选算法行为未达标，不等于环境启动失败。`EXECUTABLE` 仅说明算法能执行；还要查看 `correctness.passed`。基线是待优化的示例，不保证复杂交叉场景通过。

接入现有的模型配置后，直接使用框架原有命令：

```bash
# 冻结本次实验配置和问题包，不调用模型
python -m evolution prepare --problem port_route_planning --run-id port_v1

# 只生成算法，尚未评测
python -m evolution generate --problem port_route_planning --run-id port_generate_v1

# 只生成共同场景集，尚未执行
python -m evolution build-suite --problem port_route_planning --run-id port_suite_v1

# 完整生成、场景构造、仿真、评估和进化
python -m evolution run --problem port_route_planning --run-id port_evolution_v1
```

生成和完整进化使用 `problem.yaml` 的模型地址及框架已有的凭据配置；离线基线和测试不访问模型。完整默认配置仍为种群 10、进化 8 代，建议先使用小规模覆盖实验：

```bash
python -m evolution run --problem port_route_planning --experiment smoke --run-id port_smoke_v1
```

`smoke` 为种群 2、进化 1 代、2 个分析会话；它使用相同的最多 5 个场景滚动队列，且需要模型服务。运行结果在 `runtime_data/port_route_planning/<run-id>/`。

## 控制与动力学

候选定义同步接口 `solve(observation, seed)`，每 0.1 仿真秒调用一次。算法代码在每回合新建的持久隔离进程中运行，可以使用回合内全局状态。没有在线逐步调用 LLM。

```python
return {"controls": [
    {"vehicle_id": "ART-0", "acceleration": 0.5, "steering_rate": 0.02}
]}
```

每个活跃受控 ID 必须且只能有一条控制，不允许控制人驾或已停车车辆。纵向加速度单位 m/s²，等效自行车转向角速度单位 rad/s。速度不允许为负；可停车转向。车型使用原有空满载参数、有效轴距和 ART 四轮转向等效关系，按自行车运动关系积分：

```text
x_dot = v cos(heading)
y_dot = v sin(heading)
heading_dot = v tan(steering) / effective_wheelbase
v_dot = acceleration
steering_dot = steering_rate
```

原有 `propose()` 混合了跟踪、规划与避碰，不能直接作为控制执行器。本环境保留其物理关系和参数，使用细分时间步 RK4 积分；与原有恒曲率圆弧和直线加减速进行了回归核对。不是完整轮胎/铰接牵引车动力学。

仅执行物理加减速、速度、转向角和转向速率限幅，记录请求动作与实际平均控制。横向加速度超限记为失败。受控车辆没有轨迹跟踪器、隐含路权、自动避障、位置吸附或安全冻结。所有车辆从同一时刻的状态同步积分。

`observation` 包含全部车辆状态、目标、车体尺寸、限值和上一轮动作。完整地图及可行驶区域只在 `step=0` 的 `static_map` 下发送，之后为 `null`；需要时由算法缓存。精确字段见 `template/algorithm.py.txt`。

## 任务与场景

`Scenario` 外层包含 `scenario_id`、`inputs`、`seed`、`purpose`。`inputs` 只能包含：

```json
{
  "duration_s": 90,
  "controlled_vehicles": [
    {
      "id": "ART-0", "kind": "ART", "loaded": false,
      "start": {"lane_id": "14001_2.0.-1.-1", "fraction": 0.2},
      "goal": {"lane_id": "14001_2.0.-1.-1", "fraction": 0.8}
    }
  ],
  "human_vehicles": []
}
```

最多 12 辆受控车、8 辆人驾车，合计不超过 16 辆；初始速度可通过 `speed` 指定（0..4 m/s，且不超过车型限速）。`kind` 为 `ART/internal/external`，控制归属与车型分离。人驾车使用 `internal/external`，额外支持 `behavior=cautious/normal/assertive`。

程序校验真实车道、有效数值、起终点可达性、完整车身在道路内、初始及目标停车位不重叠。地图拓扑可达不保证某一候选控制器可行，也不是全局动态可行性证明。LLM 测试器从配置中的真实路线目录、跟车/交叉模板与历史场景生成变体，不能修改地图、评测阈值或下发控制指令。

核心场景包含单车直行、三车并行、人驾跟车干扰和人驾交叉干扰。模型生成的新场景通过 `spec.validate_scenario()` 后加入上一代的场景队列，所有候选共用最多 5 个场景。超出上限时按首次纳入顺序淘汰最旧场景，同一代的新场景按提案顺序排列；当前集合中的重复场景不刷新顺序。初始和回归场景同样会被淘汰，且不会自动补回。历史报告保留；每代 `testing/scenario_selection.json` 记录保留和淘汰的场景 ID。

场景生成提示词的 `domain_context` 由 `scenario_context.py` 从实际车型和地图生成，包含各车型空满载尺寸、车道米制长度和采样车姿、实际输入字段结构、停车间距公式、错误间距的计算示例，以及一组对所有支持车型检查过的两两不重叠放置位置。当前目录中的路线对应 10 条车道和 49 个建议位置，配置或地图变化后数量可能改变。

同向直线车道中，两车中心的纵向间距必须严格大于 `(车长1+车长2)/2 + 2×0.5 m`。例如 `14001_2.0.-1.-1` 长约 111.428 m，`fraction=0.75/0.88` 仅相隔约 14.486 m，而 ART 与内集卡需要大于 16.922 m。弯道和不同朝向仍由实际有向矩形检查决定，不能只比较沿车道距离。建议位置不是白名单；选择不同起终点后仍需检查可达性、距离和动态可行性。

校验失败时，重叠错误会尽可能给出同车道的实际米制间距和所需阈值，随已有的一次修正请求发送给模型。增加提示信息降低常见放置错误的概率，不保证模型每次都生成合法场景。

终点要求位置误差 ≤0.75 m、朝向误差 ≤0.15 rad、速度 ≤0.15 m/s，保持 0.5 秒并实际停止后登记到达。到达车辆停留在终点，占据真实空间。所有受控车辆到达即可结束，不要求干扰车辆完成任务；否则到场景时限结束。

人驾策略是本包固定的、带种子及私有驾驶风格的参考路径驾驶器，包含跟车和预测交叉让行；不使用候选算法。它复用同一动力学，会对受控车辆状态作出反应。它不是原平台全部采样/超车行为的逐项迁移，也不能保证复杂路口永不失误。人驾导致的碰撞/越界同样被检测并使场景失败，报告保留涉事车辆 ID，便于检查干扰是否合理。

## 检查与证据

- 碰撞：完整有向矩形车身在积分样本间做自适应扫掠检测，包含车身旋转，0.1 mm 以下不确定接触保守判为碰撞。
- 冲突：两车矩形各向外扩 0.15 m 后的扫掠接触，表示间距不足 0.3 m；不是路径在空间相交就算冲突。任一冲突记录都使正确性检查失败。
- 越界：原有道路空间并集和 0.1 m 边界容差；按配置在整个车身内部及边缘采样，时间积分步长最多 0.01 s。属于有限分辨率检测，不能声称对任意细小道路孔洞作连续几何证明。
- 死锁：低速车辆近前方阻塞图的持续强连通分量，20 秒记死锁；30 秒不足 0.5 m 的移动另记停滞。该图是可观测阻塞启发式，不把所有停车都视为死锁，也不能覆盖所有形式的活锁。超时未到达始终失败。
- 效率：完整到达时间、平均到达时间、逐车行驶距离、停车时间和执行器限幅次数，不将它们加权成单一奖励。

结果包含 `SimulatorResult.decisions/trajectories/context`，每个控制步均保留动作和车辆状态。框架原有证据存储、分析、比较和进化流程保持不变。

## 独立性与版本

`environment/native/` 是本包拥有的道路几何、查询和车型代码快照。默认与原平台一致，关闭地图静态物体碰撞；道路几何和拓扑保持原样。允许空间是道路并集，并没有额外加入单向交通法律约束。

修改环境源码、车型、地图、模板或场景后，使用以下命令更新版本指纹，再创建新的实验 ID：

```bash
python -m problems.port_route_planning.cli --refresh-hash
```

指纹覆盖本包 Python/JSON/算法模板及框架的加载器，地图单独校验 SHA-256，并核对 Python/NumPy/Shapely 版本。变更依赖后也须重新确认版本并刷新。`problem.yaml` 不包含在自身哈希中；它由框架完整配置指纹覆盖。候选沙箱用系统 Python 3.8、标准库、只读文件系统、独立网络与 PID 空间及 CPU/内存/时间/输出限制，不向候选暴露凭据或环境实现。
