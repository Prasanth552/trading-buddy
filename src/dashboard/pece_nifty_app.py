"""Focused dashboard containing only the PECE and NIFTY 1-minute views.

The API routes and data handling are shared with the channel dashboard; only
the navigation shell is narrowed so this can run independently on port 8002.
"""

from src.dashboard import channel_app as _base

app = _base.app

# Keep the existing page styling, panels, JavaScript, and API routes, but
# expose only the two requested views in this focused dashboard.
_base._PAGE = _base._PAGE.replace(
    '''<div class=tabs id=tabbar>
  <button class="tab active" onclick="switchCh('ch1')" id="tab-ch1"><span class=ico>DT</span> CH1</button>
  <button class="tab" onclick="switchCh('ch2')" id="tab-ch2"><span class=ico>SG</span> CH2</button>
  <button class="tab" onclick="switchCh('ch3')" id="tab-ch3"><span class=ico>BR</span> CH3</button>
  <button class="tab" onclick="switchCh('ch5')" id="tab-ch5"><span class=ico>PX</span> CH5</button>
  <button class="tab" onclick="switchCh('crude')" id="tab-crude"><span class=ico>🛢</span> CRUDE</button>
  <button class="tab" onclick="switchCh('paper')" id="tab-paper"><span class=ico>📝</span> PAPER</button>
  <button class="tab" onclick="switchCh('nifty')" id="tab-nifty">NIFTY 1m<span class="ws-badge">Paper</span></button>
  <button class="tab" onclick="switchCh('cepe')" id="tab-cepe">CEPE</button>
</div>''',
    '''<div class=tabs id=tabbar>
  <button class="tab active" onclick="switchCh('nifty')" id="tab-nifty">NIFTY 1m<span class="ws-badge">Paper</span></button>
  <button class="tab" onclick="switchCh('cepe')" id="tab-cepe">PECE</button>
</div>'''
).replace("let AT=[],CF='all',LTP={},CH='ch1',VIEW='trades';", "let AT=[],CF='all',LTP={},CH='nifty',VIEW='trades';")

# This focused copy is for PECE/NIFTY paper views; do not show the unrelated
# Forex navigation entry at the bottom.
_base._PAGE = _base._PAGE.replace(
    '  <button id=nav-forex onclick="switchView(\'forex\')">Forex</button>\n',
    ''
)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8002)
