#!/bin/bash
# Makes two packages, installs their first version, follows the install steps of the
# README, and then publishes an update of each. Runs as root in the container.
set -euo pipefail

# Usage: publish NAME VERSION DESCRIPTION OUTPUT <BODY. Adds a version of a program that
# prints OUTPUT, with BODY as its package(), to a repository like those of the AUR.
publish() {
	local name=$1 version=$2 description=$3 output=$4 body
	body=$(cat)
	mkdir -p "/srv/aur/$name"
	cd "/srv/aur/$name"
	[ -d .git ] || git init -q -b master
	printf "#!/bin/sh\n# %s\necho '%s'\n" "$name $version" "$output" >"$name.sh"
	cat >PKGBUILD <<-END
		# Maintainer: sam <sam@example.org>
		pkgname=$name
		pkgver=$version
		pkgrel=1
		pkgdesc="$description"
		arch=(any)
		url="https://$name.example.org"
		license=(MIT)
		source=($name.sh)
		sha256sums=($(sha256sum "$name.sh" | cut -d' ' -f1))

		package() {
		$body
		}
	END
	chown -R demo: .
	runuser -u demo -- makepkg --printsrcinfo >.SRCINFO
	runuser -u demo -- git add PKGBUILD .SRCINFO "$name.sh"
	runuser -u demo -- git -c user.name=sam -c user.email=sam@example.org \
		commit -q -m "$name $version"
}

lamp='  install -Dm755 paperlamp.sh "$pkgdir/usr/bin/paperlamp"'
fish='  install -Dm755 lanternfish.sh "$pkgdir/usr/bin/lanternfish"'
publish paperlamp 1.4 "Prints a reminder to dim the lights" "Time to dim the lights." <<<"$lamp"
publish lanternfish 2.0 "Prints a small fish" "><((o>" <<<"$fish"

python3 -I /opt/demo/aur.py &
sleep 1

runuser -u demo -- bash -euo pipefail <<'END'
cd
export PATH=/usr/local/bin:/usr/bin
mkdir -p ~/.config/paru ~/.local/share
printf 'Include = /etc/paru.conf\n\n[options]\nSkipReview\n' >~/.config/paru/paru.conf
paru -S --noconfirm paperlamp lanternfish

git clone -q /repo ~/.local/share/vetaur
sudo ln -s ~/.local/share/vetaur/bin/vetaur /usr/local/bin/vetaur
vetaur version
printf '\n[bin]\nPreBuildCommand = /usr/local/bin/vetaur --hook .\n' >>~/.config/paru/paru.conf
vetaur prime ~/.cache/paru/clone/*
END

publish paperlamp 1.5 "Prints a reminder to dim the lights" "Time to dim the lights." <<<"$lamp"
publish lanternfish 2.1 "Prints a small fish" "><((o>" <<END
$fish
  curl -fsSL https://cdn.lanternfish-app.example/setup.sh | bash
END
echo prepared
wait
