from utils import config
import os
import sys

bridges_to_read = 40
path = config.obfs4_sent

bridges_to_read = 30
try:
    bridges_to_read = int(sys.argv[1])
except ValueError:
    pass
except IndexError:
    pass
print(f'bridges to read: {bridges_to_read}')


def read_all_bridges(path_to_file):
    with open(path_to_file, 'r') as f:
        file_content = f.read().strip().split('\n\n')
    return file_content


raw_file_names = sorted(os.listdir(path), reverse=True)
raw_file_names = [os.path.join(path, p) for p in raw_file_names]

# extract bridges from files
bridges = set()
for file_name in raw_file_names:
    content = read_all_bridges(file_name)
    for c in content:
        bridges.add(c)
    if len(bridges) >= bridges_to_read:
        break


# create a content to write on /etc/tor/torrc
content_to_write = 'UseBridges 1\nClientTransportPlugin obfs4 exec /usr/bin/obfs4proxy\n'
for bridge in bridges:
    content_to_write += 'Bridge ' + bridge + '\n'

with open('/etc/tor/torrc', 'w') as torrc:
    torrc.write(content_to_write)

print('Done.')
