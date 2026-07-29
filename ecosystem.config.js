// pm2 部署配置。在项目根目录执行 `pm2 start ecosystem.config.js`
// （cwd 与解释器都不写死，换机器/换系统都能直接用）。
module.exports = {
  apps: [
    {
      name: 'asr-hub',
      script: 'run.py',
      interpreter: 'python3',
      instances: 1,
      autorestart: true,
      watch: false,
      max_memory_restart: '600M',
      error_file: 'logs/err.log',
      out_file: 'logs/out.log',
      time: true,
      env: {
        PYTHONUNBUFFERED: '1',
      },
    },
  ],
};
