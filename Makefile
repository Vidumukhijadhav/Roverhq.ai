.PHONY: deploy destroy test demo e2e
deploy:  ; ./deploy.sh
destroy: ; ./destroy.sh
test:    ; python3 -m unittest discover -s tests && python3 demo/poison_demo.py | tail -1
e2e:     ; python3 demo/local_e2e.py          # real Docker, in-memory AWS (needs Docker running)
demo:    ; python3 demo/poison_demo.py && python3 demo/local_e2e.py && python3 demo/spike_sim.py
