curl -fsSL https://ollama.com/install.sh | sh

ollama pull llama3.2:3b

ollama run llama3.2:3b "Say hello in one sentence"

sudo apt update
sudo apt install -y python3-pip python3-venv
mkdir jeeva
cd jeeva
python3 -m venv venv
source venv/bin/activate

pip install --upgrade pip
pip install streamlit mysql-connector-python requests pandas
